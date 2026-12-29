"""Bounded, single-flight Smart Turn predictions on local audio."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np

from ..debug import debug_log
from .speech_detector import Model


SMART_TURN = Model(
    "smart-turn-v3.2-cpu.onnx",
    "https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/"
    "f766f81d3cfdf7737ac64aad813d91bbfd56bf93/smart-turn-v3.2-cpu.onnx",
    8679182,
    "2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f",
)
_SAMPLES = 8 * 16000


class Decision:
    """Poll done() from the listener loop. Only result() can wait."""

    def __init__(self, timeout: float):
        self._deadline = time.perf_counter() + timeout
        self._ready = threading.Event()
        self._answer = None

    def done(self) -> bool:
        return self._ready.is_set() or time.perf_counter() >= self._deadline

    def result(self) -> bool | None:
        probability = self.probability()
        return None if probability is None else probability > 0.5

    def probability(self) -> float | None:
        """Read the completion score under the same deadline as result()."""
        while not self.done():
            self._ready.wait(max(0, self._deadline - time.perf_counter()))
        return self._answer

    def _finish(self, answer):
        if time.perf_counter() < self._deadline:
            self._answer = answer
        else:
            debug_log("Smart Turn prediction expired", "voice")
        self._ready.set()


class SmartTurn:
    def __init__(self, session, timeout: float = 0.15):
        if not 0 < timeout <= 1:
            raise ValueError("Expected a timeout of up to one second")
        from faster_whisper.feature_extractor import FeatureExtractor

        self._extract = FeatureExtractor(chunk_length=8)
        self._session = session
        self._timeout = timeout
        self._busy = threading.Lock()

    def submit(self, audio: np.ndarray) -> Decision | None:
        """Snapshot the latest mono 16 kHz float audio without waiting for inference."""
        if not audio.size or not self._busy.acquire(blocking=False):
            return None
        decision = Decision(self._timeout)
        try:
            clip = audio[-_SAMPLES:].astype(np.float32, copy=True)
            threading.Thread(target=self._predict, args=(clip, decision), daemon=True).start()
        except Exception:
            self._busy.release()
            return None
        return decision

    def _predict(self, clip, decision):
        answer = None
        try:
            if clip.ndim != 1 or not np.isfinite(clip).all():
                return
            # Pipecat normalises *after* left padding, including silence in the variance.
            samples = np.pad(clip, (_SAMPLES - clip.size, 0))
            samples = (samples - samples.mean()) / np.sqrt(samples.var() + 1e-7)
            features = self._extract(samples, padding=False).astype(np.float32)
            score = self._session.run(None, {"input_features": features[None, :]})[0].item()
            if 0 <= score <= 1:
                answer = float(score)
        except Exception as exc:
            debug_log(f"Smart Turn unavailable ({type(exc).__name__})", "voice")
        finally:
            self._busy.release()
            decision._finish(answer)


def load_smart_turn(folder: Path, *, download: bool = False) -> SmartTurn | None:
    try:
        detector = SmartTurn(SMART_TURN.session(folder, download))
    except Exception as exc:
        debug_log(f"Smart Turn unavailable ({type(exc).__name__})", "voice")
        return None
    debug_log("Smart Turn ready", "voice")
    return detector
