"""Local voice activity on 10, 20 or 30 ms of mono 16 kHz int16 PCM."""
from __future__ import annotations

import hashlib
import queue
import threading
import warnings
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

from ..debug import debug_log
from ..utils.model_files import ensure_verified_file
from ..utils.onnx_privacy import disable_onnxruntime_telemetry


@dataclass(frozen=True)
class Model:
    filename: str
    url: str
    size: int
    sha256: str

    def session(self, folder: Path, download: bool):
        """Explicit setup only, outside capture. Offline unless download is requested."""
        path = folder.resolve() / self.filename
        if download:
            # An absolute target keeps the shared verifier in the caller's cache.
            ensure_verified_file(str(path), self.url, self.sha256, self.filename)
        if path.stat().st_size != self.size:
            raise ValueError("Unexpected model size")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != self.sha256:
            raise ValueError("Unexpected model digest")
        disable_onnxruntime_telemetry()
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        return ort.InferenceSession(data, options, providers=["CPUExecutionProvider"])


SILERO = Model(
    "silero_vad.onnx",
    "https://raw.githubusercontent.com/snakers4/silero-vad/v6.3/src/silero_vad/data/silero_vad.onnx",
    2204103,
    "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31",
)


class SpeechDetector(Protocol):
    def feed(self, pcm: np.ndarray) -> bool | None:
        """Speech, silence or unavailable. Call on the listener thread."""
        ...

    def reset(self) -> None: ...


class WebRTC:
    def __init__(self, aggressiveness: int = 2):
        self._mode = aggressiveness
        self.reset()

    def reset(self):
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="pkg_resources is deprecated.*",
                                    category=UserWarning, module="webrtcvad")
            import webrtcvad

        self._vad = webrtcvad.Vad(self._mode)

    def feed(self, pcm: np.ndarray) -> bool | None:
        try:
            return bool(self._vad.is_speech(pcm.tobytes(), 16000))
        except Exception:
            return None


def _run_windows(session, requests, replies):
    while (inputs := requests.get()) is not None:
        try:
            score, state = session.run(None, inputs)
            probability = score.item()
            if not 0 <= probability <= 1:
                raise ValueError("Invalid probability")
            replies.put((probability >= 0.5, state))
        except Exception:
            replies.put(None)
            return
        finally:
            del inputs


class Silero:
    """Single stream. Keep the last verdict between complete 32 ms windows."""

    def __init__(self, session):
        self._requests = queue.SimpleQueue()
        self._replies = queue.SimpleQueue()
        self._stop = weakref.finalize(self, self._requests.put, None)
        threading.Thread(target=_run_windows, args=(session, self._requests, self._replies),
                         daemon=True, name="silero-vad").start()
        self.reset()

    def reset(self):
        self._pending = np.empty(0, np.int16)
        self._context = np.zeros(64, np.float32)
        self._state = np.zeros((2, 1, 128), np.float32)
        self._speech = False

    def feed(self, pcm: np.ndarray) -> bool | None:
        if not self._stop.alive:
            return None
        self._pending = np.concatenate((self._pending, pcm))
        if self._pending.size < 512:
            return self._speech
        window = self._pending[:512].astype(np.float32) / 32768
        self._pending = self._pending[512:]
        inputs = {"input": np.concatenate((self._context, window))[None, :],
                  "state": self._state, "sr": np.array(16000, np.int64)}
        self._requests.put(inputs)
        try:
            result = self._replies.get(timeout=0.01)
        except queue.Empty:
            result = None
        if result is None:
            self._stop()
            debug_log("Silero unavailable, keeping standard speech detection", "voice")
            return None
        self._context = window[-64:]
        self._speech, self._state = result
        return self._speech


def load_silero(folder: Path, *, download: bool = False) -> Silero | None:
    try:
        detector = Silero(SILERO.session(folder, download))
    except Exception as exc:
        debug_log(f"Silero unavailable ({type(exc).__name__})", "voice")
        return None
    debug_log("Silero ready", "voice")
    return detector
