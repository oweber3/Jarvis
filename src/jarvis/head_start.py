"""The head start: the microphone and the speech model, begun before the daemon is even imported.

Importing the daemon and loading speech recognition take seconds. Opening the microphone takes a fraction
of one. So the microphone opens first and keeps the last few seconds of sound in memory, and the speech
model loads while everything else is imported and set up. The listener then takes over both
(``listening/listening.spec.md``, Head start). Only light imports belong at the top of this file.
"""
from __future__ import annotations

import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .debug import debug_log

# Speech from before the listener takes over is kept for this long; older sound is dropped.
KEEP_SEC = 15.0
# How long an open may take before Windows is taken to be blocking the microphone.
OPEN_TIMEOUT_SEC = 5.0

_started: Optional["HeadStart"] = None


class EarlyMicrophone:
    """One capture stream that remembers recent sound until a listener takes it over."""

    def __init__(self, frame_ms: int):
        self.frame_ms = frame_ms
        self.stream: Any = None
        self.rate = 0
        self.channels = 0
        self.stream_kwargs: dict = {}
        self.heard = threading.Event()  # the first block of sound arrived
        self._lock = threading.Lock()
        self._blocks: deque = deque(maxlen=max(1, int(KEEP_SEC * 1000 / frame_ms)))
        self._sink: Optional[Callable] = None

    def _on_audio(self, indata, frames, time_info, status) -> None:
        data = bytes(indata)
        with self._lock:
            sink = self._sink
            if sink is None:
                self._blocks.append(data)
        if sink is None:
            self.heard.set()
        else:
            sink(self._samples(data), frames, time_info, status)

    def _samples(self, data: bytes):
        import numpy as np
        return np.frombuffer(data, dtype=np.float32).reshape(-1, self.channels)

    def open(self, sd, sample_rate: int, stream_kwargs: dict) -> None:
        from .utils.audio_capture import open_input_stream
        from .utils.audio_lock import stream_opened
        # Not under portaudio_lock: an open Windows blocks can hang, and nothing else uses audio yet.
        self.stream, self.rate, self.channels = open_input_stream(
            sd, sample_rate, self.frame_ms, stream_kwargs, callback=self._on_audio, serialise=False, raw=True)
        stream_opened(self.stream)
        self.stream_kwargs = stream_kwargs
        try:
            self.stream.start()
        except Exception:
            self.close()
            raise

    @property
    def waiting_blocks(self) -> int:
        return len(self._blocks)

    def hand_over(self, sink: Callable) -> int:
        """Give ``sink`` everything kept, in order, and every later block. Returns how many were kept."""
        with self._lock:  # a block captured now waits here, so it stays behind the kept ones
            kept = len(self._blocks)
            while self._blocks:
                sink(self._samples(self._blocks.popleft()), 0, None, None)
            self._sink = sink
        return kept

    def close(self) -> None:
        stream, self.stream = self.stream, None
        self._blocks.clear()
        if stream is None:
            return
        from .utils.audio_lock import portaudio_lock, stream_closed
        with portaudio_lock:
            try:
                stream.abort()
                stream.close()
                stream_closed(stream)
            except Exception as exc:
                debug_log(f"early microphone close failed ({type(exc).__name__})", "voice")


@dataclass
class LoadedWhisper:
    """A speech model that has already transcribed once, and the settings it was loaded with."""

    model: Any
    name: str
    device: str
    compute: str
    cpu_threads: int


class HeadStart:
    """Opens the microphone, then loads the speech model on its own thread."""

    def __init__(self):
        self._microphone: Optional[EarlyMicrophone] = None
        self._open_thread: Optional[threading.Thread] = None
        self._open_over = threading.Event()
        self._whisper: Optional[LoadedWhisper] = None
        self._whisper_thread: Optional[threading.Thread] = None
        self._closed = False
        self._too_late = False  # the listener went on without this microphone
        self._lock = threading.Lock()

    def start(self) -> None:
        """Returns once the microphone is open, or cannot be: until then no other thread may load DLLs."""
        self._open_thread = threading.Thread(target=self._open, name="early-microphone", daemon=True)
        self._open_thread.start()
        self._open_over.wait(OPEN_TIMEOUT_SEC)
        self._whisper_thread = threading.Thread(target=self._load_whisper, name="early-whisper", daemon=True)
        self._whisper_thread.start()

    def _open(self) -> None:
        from .utils.audio_lock import stream_closed, stream_opened
        opening = threading.current_thread()
        stream_opened(opening)  # an open Windows blocks keeps PortAudio from being restarted meanwhile
        try:
            opened = self._open_microphone()
        finally:
            stream_closed(opening)
            self._open_over.set()
        if opened is not None:
            self._announce(opened)

    def _open_microphone(self) -> Optional[EarlyMicrophone]:
        started = time.monotonic()
        try:
            from .utils.audio_capture import import_sounddevice, resolve_input_device
            sd = import_sounddevice()
            if sd is None:
                return None
            from .config import configured_microphone
            device, frame_ms, sample_rate = configured_microphone()
            microphone = EarlyMicrophone(frame_ms if frame_ms in (10, 20, 30) else 20)
            microphone.open(sd, sample_rate, resolve_input_device(sd, device))
        except Exception as exc:
            # The listener opens it again and explains what is wrong.
            debug_log(f"early microphone unavailable ({type(exc).__name__})", "voice")
            return None
        with self._lock:
            wanted = not self._closed and not self._too_late
            if wanted:
                self._microphone = microphone
        if not wanted:
            microphone.close()
            return None
        debug_log(f"microphone open after {time.monotonic() - started:.2f}s", "voice")
        return microphone

    @staticmethod
    def _announce(microphone: EarlyMicrophone) -> None:
        """Say that Jarvis can hear once sound really arrives, not merely once the open succeeds."""
        if not microphone.heard.wait(1.0):
            debug_log("the early microphone delivered no sound yet", "voice")
            return
        if microphone.stream is None:
            return  # closed meanwhile: the listener opens the one that was asked for
        from .desktop_events import DesktopEvent, emit
        emit(DesktopEvent.LISTENER_HEARING)
        print("👂 Hearing you already; speech recognition is still loading", flush=True)

    def _load_whisper(self) -> None:
        """Load the ordinary case: a complete local copy, on the first device and precision asked for.

        Anything else (a download, a fallback, a failure) is left to the listener, which reports it.
        """
        started = time.monotonic()
        try:
            from .listening.whisper_setup import (
                _probe_windows_cuda_libraries, local_whisper_files, warm_up, whisper_threads,
            )
            from .config import load_settings
            cfg = load_settings()
            if getattr(cfg, "whisper_backend", "auto") == "mlx":
                return
            name = getattr(cfg, "whisper_model", "small")
            compute = getattr(cfg, "whisper_compute_type", "int8")
            device, _ = _probe_windows_cuda_libraries(getattr(cfg, "whisper_device", "auto"))
            folder = local_whisper_files(name)
            if folder is None or self._closed:
                return
            from faster_whisper import WhisperModel
            threads = whisper_threads() if device in ("cpu", "auto") else 0
            model = WhisperModel(folder, device=device, compute_type=compute, cpu_threads=threads)
            if self._closed:
                return
            warm_up(model, cpu_mode=str(getattr(model.model, "device", device)).lower() == "cpu")
            self._whisper = LoadedWhisper(model, name, device, compute, threads)
            debug_log(f"speech model loaded early in {time.monotonic() - started:.2f}s", "voice")
        except Exception as exc:
            debug_log(f"early speech model unavailable ({type(exc).__name__})", "voice")

    @property
    def microphone_blocked(self) -> bool:
        """The open never came back: Windows is holding the microphone."""
        return self._open_thread is not None and not self._open_over.is_set()

    @property
    def open_thread(self) -> Optional[threading.Thread]:
        return self._open_thread

    def take_microphone(self) -> Optional[EarlyMicrophone]:
        with self._lock:
            microphone, self._microphone = self._microphone, None
            self._too_late = True
        return microphone

    def take_whisper(self, name: str, device: str, compute: str) -> Optional[LoadedWhisper]:
        """Wait for the early load, and return it when it is the model asked for."""
        if self._whisper_thread is not None:
            self._whisper_thread.join()
        loaded, self._whisper = self._whisper, None
        if loaded and (loaded.name, loaded.device, loaded.compute) == (name, device, compute):
            return loaded
        return None

    def close(self) -> None:
        """Let go of whatever nobody took."""
        with self._lock:
            self._closed = True
            microphone, self._microphone = self._microphone, None
        self._whisper = None
        if microphone is not None:
            microphone.close()


def begin() -> None:
    """Start once per process, on Windows. Later runs in the same process start the ordinary way."""
    global _started
    if _started is not None or sys.platform != "win32":
        return
    try:
        _started = HeadStart()
        _started.start()
    except Exception as exc:
        debug_log(f"head start skipped ({type(exc).__name__})", "voice")


def microphone_open() -> bool:
    """Whether the first listener will find a microphone that is already open."""
    return isinstance(_started, HeadStart) and _started._microphone is not None


def let_go() -> None:
    """Close a head start no listener has claimed."""
    unused = claim()
    if unused is not None:
        unused.close()


def claim() -> Optional[HeadStart]:
    """The head start of this process, for the first listener. It belongs to the caller afterwards."""
    global _started
    current = _started
    if isinstance(current, HeadStart):
        _started = _CLAIMED
        return current
    return None


_CLAIMED: Any = object()
