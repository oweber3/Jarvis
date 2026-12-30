"""
Voice Listener - Main orchestrator for voice capture and processing.

Coordinates audio capture, speech recognition, echo detection, and state management.
"""

from __future__ import annotations
import functools
import math
import os
import threading
import time
import queue
import sys
import platform
import re
import weakref
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional, TYPE_CHECKING, Any, Callable, Literal
from datetime import datetime

from rapidfuzz import fuzz

from .echo_detection import EchoDetector, Playback
from ..autopilot import session as autopilot
from .state_manager import StateManager, ListeningState
from ..utils.audio_lock import portaudio_lock, refresh_audio_devices, stream_closed, stream_opened, take_refresh_request
from ..utils.audio_capture import import_sounddevice, mono_capture, open_input_stream, resolve_input_device
from .wake_detection import is_wake_word_detected, extract_query_after_wake, is_bare_wake_word
from .transcript_buffer import TranscriptBuffer
from .latency import TurnLatency
from .speaker_verification import Verdict, create_verifier
from .intent_judge import (
    IntentJudgment,
    _is_low_power_mode_enabled,
    create_intent_judge,
    warm_up_chat_model,
)
from ..assistant_state import AssistantState, set_state, replace_state
from ..desktop_events import DesktopEvent, VOICE_MESSAGES, emit as emit_desktop_event
from .. import voice_levels
from ..bridge import modes as reply_modes
from ..debug import debug_log
from ..reply.cancellation import EarlyReply, Progress
from ..reply.streaming import VoiceReply
from ..llm import get_embedding_backend
from ..utils.location import is_location_available

if TYPE_CHECKING:
    from .speech_detector import Silero
    from ..memory.db import Database
    from ..memory.conversation import DialogueMemory


@dataclass(frozen=True)
class LowConfidenceEvent:
    """A rejected Whisper segment, available in memory to listener consumers."""

    confidence: float
    transcript: str
    reason: Literal["low_confidence"] = "low_confidence"


def is_whisper_hallucination(no_speech_prob: float, threshold: float) -> bool:
    """Shared Whisper no-speech gate.

    Whisper can report high `avg_logprob` confidence on hallucinated phrases
    when the audio is silent or noise. `no_speech_prob` is an independent
    signal and must be checked first. Used by both the faster-whisper path
    (`_filter_noisy_segments`) and the MLX path (`_transcribe_audio`) so
    both backends apply identical policy.
    """
    return no_speech_prob >= threshold


@dataclass(frozen=True, slots=True)
class _Captured:
    samples: Any
    owner: Optional[autopilot.CaptureOwner]
    playback: Optional[Playback]


@dataclass(frozen=True)
class _TranscriptionJob:
    audio: Any
    start_time: float
    end_time: float
    speech_end_time: float
    energy: float
    dictation_generation: int
    captured_during_tts: bool
    captured_tts_start_time: float
    # When the VAD heard voice (start_time is backdated by the pre-roll); 0 when unknown.
    voice_onset_time: float = 0.0
    live: Any = None
    probe: bool = False
    owner: Optional[autopilot.CaptureOwner] = None
    playback: Optional[Playback] = None


@dataclass(frozen=True)
class _TranscriptionResult:
    text: str
    language: Optional[str]
    low_confidence_events: tuple[LowConfidenceEvent, ...]
    start_time: float
    end_time: float
    speech_end_time: float
    energy: float
    dictation_generation: int
    captured_during_tts: bool
    captured_tts_start_time: float
    speaker_verdict: Verdict = Verdict.UNKNOWN
    voice_onset_time: float = 0.0
    live: Any = None
    probe: bool = False
    owner: Optional[autopilot.CaptureOwner] = None
    playback: Optional[Playback] = None


@dataclass
class _Judging:
    future: Future
    cancel: threading.Event
    started: float
    decide: Callable[[Optional[IntentJudgment]], None]
    engaged_here: bool
    deadline: float


REPLY_LIMIT = 90.0


@dataclass
class _ReplyWait:
    started: float
    deadline: float
    progress: Progress
    stage: DesktopEvent = DesktopEvent.WAITING_QUEUE
    shown: bool = False


def whisper_threads() -> int:
    """Leave logical siblings available for capture, speech detection and synthesis."""
    import psutil

    logical = os.cpu_count() or 4
    return min(8, logical, psutil.cpu_count(logical=False) or logical)


def _leading_request(text: str, names: list[str]) -> str:
    for name in sorted(names, key=len, reverse=True):
        if name.strip() and (match := re.match(rf"\s*{re.escape(name)}(?!\w)", text, re.I)):
            return text[match.end():].lstrip(" ,.!?;:").strip()
    return ""


def _judge(call, cancel: threading.Event) -> Optional[IntentJudgment]:
    """Only inference runs here. The transport watches the same Stop signal."""
    from ..reply.cancellation import cancel_scope, RequestCancelled
    try:
        with cancel_scope(cancel):
            return None if cancel.is_set() else call()
    except RequestCancelled:
        return None
    except Exception as exc:
        debug_log(f"intent judge failed ({type(exc).__name__})", "voice")
        return None


# Audio processing imports (optional)
try:
    sd = import_sounddevice()
    import warnings
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message='pkg_resources is deprecated',
                                category=UserWarning, module='webrtcvad')
        import webrtcvad
    import numpy as np
except ImportError as e:
    sd = None
    webrtcvad = None
    np = None
    # Log import error for debugging
    print(f"  ⚠️  Audio import error: {e}", flush=True)
    print("     This may indicate PortAudio is not found", flush=True)
    import sys as _sys
    if _sys.platform == 'linux':
        print("     On Linux, ensure PortAudio is installed: sudo apt install libportaudio2", flush=True)
    del _sys
except OSError as e:
    # PortAudio loading errors appear as OSError
    sd = None
    webrtcvad = None
    np = None
    print(f"  ❌ PortAudio initialisation failed: {e}", flush=True)
    print("     Please reinstall the application or check audio drivers", flush=True)
    import sys as _sys
    if _sys.platform == 'linux':
        print("     On Linux, ensure PortAudio is installed: sudo apt install libportaudio2", flush=True)
    del _sys

# Whisper backend imports - try MLX first on Apple Silicon, fall back to faster-whisper
MLX_WHISPER_AVAILABLE = False
FASTER_WHISPER_AVAILABLE = False

def _is_apple_silicon() -> bool:
    """Check if running on Apple Silicon Mac."""
    return sys.platform == "darwin" and platform.machine() == "arm64"


def _get_mic_permission_hint() -> str:
    """Return platform-appropriate microphone permission guidance."""
    if sys.platform == 'win32':
        return "Windows Settings > Privacy > Microphone > Allow apps to access"
    elif sys.platform == 'darwin':
        return "System Settings > Privacy & Security > Microphone"
    else:
        return "`pactl list sources` or audio settings for your desktop environment"

def _resample(audio, src_rate: int, dst_rate: int):
    """Resample a 1-D float32 numpy array from *src_rate* to *dst_rate*.

    Uses linear interpolation — fast and good enough for speech going into Whisper.
    """
    if src_rate == dst_rate or np is None:
        return audio
    ratio = dst_rate / src_rate
    n_out = int(len(audio) * ratio)
    indices = np.arange(n_out) / ratio
    return np.interp(indices, np.arange(len(audio)), audio).astype(np.float32)


def _setup_nvidia_dll_path() -> None:
    """Add NVIDIA CUDA DLL directories to PATH on Windows.

    The pip packages nvidia-cublas-cu12 and nvidia-cudnn-cu12 install DLLs
    under site-packages/nvidia/*/bin/ which isn't on PATH by default.
    PyInstaller bundles place them in {app}/cuda/. This function finds
    both locations and prepends them to PATH so ctypes.CDLL can find them.
    """
    import os

    dirs_to_add = []

    # 1. Check for NVIDIA pip packages in site-packages
    try:
        import nvidia.cublas  # type: ignore[import-untyped]
        for pkg_path in nvidia.cublas.__path__:
            bin_dir = os.path.join(pkg_path, "bin")
            if os.path.isdir(bin_dir):
                dirs_to_add.append(bin_dir)
    except (ImportError, AttributeError):
        pass

    try:
        import nvidia.cudnn  # type: ignore[import-untyped]
        for pkg_path in nvidia.cudnn.__path__:
            bin_dir = os.path.join(pkg_path, "bin")
            if os.path.isdir(bin_dir):
                dirs_to_add.append(bin_dir)
    except (ImportError, AttributeError):
        pass

    # 2. Check for CUDA DLLs in app directory (installed by install_cuda.ps1)
    # For frozen apps: check next to the executable (not _MEIPASS, since
    # CUDA libs are downloaded post-install, not bundled in the archive)
    if getattr(sys, "frozen", False):
        app_dir = os.path.dirname(sys.executable)
    else:
        app_dir = None

    if app_dir:
        cuda_dir = os.path.join(app_dir, "cuda")
        if os.path.isdir(cuda_dir):
            dirs_to_add.append(cuda_dir)

    # 3. Register DLL directories (must happen before ctypes.CDLL probes)
    # Use both os.add_dll_directory (for ctypes.CDLL) and PATH (for
    # subprocess/child processes). On Windows, PATH changes after process
    # start don't affect ctypes.CDLL search — add_dll_directory is needed.
    if dirs_to_add:
        current_path = os.environ.get("PATH", "")
        new_entries = os.pathsep.join(dirs_to_add)
        os.environ["PATH"] = new_entries + os.pathsep + current_path
        for d in dirs_to_add:
            try:
                os.add_dll_directory(d)
            except (OSError, AttributeError):
                pass
            debug_log(f"added NVIDIA DLL path: {d}", "voice")


@functools.lru_cache(maxsize=None)
def _probe_cuda_available() -> tuple[bool, list[str]]:
    """Probe cuBLAS + cuDNN availability once per process and cache the result.

    The version ranges intentionally span more than the currently pinned
    versions in `installer/windows/install_cuda.ps1` (`cublas64_12.dll`,
    `cudnn_ops64_9.dll`) so a future installer bump doesn't silently fall
    back to CPU until this probe is updated too. A bump outside the
    existing range still requires widening these ranges — the relationship
    is by convention, not enforced.

    Cached because DLLs don't appear or disappear while the process is
    running, and the scan does up to 18 `LoadLibrary` calls on a miss.
    """
    _setup_nvidia_dll_path()

    missing_libs: list[str] = []
    cublas_found = False
    cudnn_found = False
    try:
        import ctypes

        for ver in range(20, 10, -1):
            try:
                ctypes.CDLL(f"cublas64_{ver}.dll")
                cublas_found = True
                debug_log(f"cuBLAS found (cublas64_{ver}.dll)", "voice")
                break
            except OSError:
                continue
        if not cublas_found:
            missing_libs.append("cuBLAS")

        for ver in range(15, 7, -1):
            try:
                ctypes.CDLL(f"cudnn_ops64_{ver}.dll")
                cudnn_found = True
                debug_log(f"cuDNN found (cudnn_ops64_{ver}.dll)", "voice")
                break
            except OSError:
                continue
        if not cudnn_found:
            missing_libs.append("cuDNN")
    except Exception as e:
        debug_log(f"CUDA library probe failed: {e}", "voice")

    return cublas_found and cudnn_found, missing_libs


def _probe_windows_cuda_libraries(device: str) -> tuple[str, list[str]]:
    """Return the device to use and any missing CUDA lib names.

    Short-circuits on non-Windows or non-CUDA device strings. Otherwise
    delegates to the cached `_probe_cuda_available()` so the expensive DLL
    scan only runs once per process lifetime.
    """
    if sys.platform != "win32" or device not in ("auto", "cuda"):
        return device, []

    available, missing_libs = _probe_cuda_available()
    if not available:
        return "cpu", missing_libs
    return device, []


def _print_cuda_unavailable_hint(missing_libs: list[str]) -> None:
    """Print the user-facing CUDA-missing message and recovery hint.

    The hint deliberately points at the tray action, not at "reinstall the
    app". The Inno Setup task only fires once and skips on stale marker
    files, so reinstalling without first deleting `{app}\\cuda` rarely
    fixes the underlying problem. The tray action re-runs install_cuda.ps1
    directly with UAC, which is the actual recovery path.
    """
    debug_log(f"CUDA libraries missing: {missing_libs}, forcing CPU mode", "voice")
    print("  ℹ️  CUDA not available, using CPU mode", flush=True)
    if missing_libs:
        print(f"     Missing: {', '.join(missing_libs)}", flush=True)
    print(
        "  💡 For GPU acceleration, choose Help > Reinstall GPU libraries in the Jarvis tray menu",
        flush=True,
    )


try:
    if _is_apple_silicon():
        import mlx_whisper
        MLX_WHISPER_AVAILABLE = True
except Exception:
    mlx_whisper = None

# faster_whisper (with ctranslate2 and PyAV, about 0.2 s) is imported when the model is loaded on
# the listener thread, not when this module is imported; see _faster_whisper_model_class.
WhisperModel = None
try:
    import importlib.util as _importlib_util
    FASTER_WHISPER_AVAILABLE = _importlib_util.find_spec("faster_whisper") is not None
except Exception:
    FASTER_WHISPER_AVAILABLE = False


def _faster_whisper_model_class():
    """``faster_whisper.WhisperModel``, imported on first use, or None when it cannot be imported."""
    global WhisperModel, FASTER_WHISPER_AVAILABLE
    if WhisperModel is None and FASTER_WHISPER_AVAILABLE:
        try:
            from faster_whisper import WhisperModel as model_class
            WhisperModel = model_class
        except Exception:
            # Catch broad: the faster-whisper import chain can raise ValueError
            # (e.g. "psutil.__spec__ is not set") in some environments.
            FASTER_WHISPER_AVAILABLE = False
    return WhisperModel if FASTER_WHISPER_AVAILABLE else None


def _faster_whisper_source(model_name: str, *, local_only: bool = False) -> str:
    """Resolve Turbo to the same local snapshot on every load, including retries."""
    if model_name != "large-v3-turbo":
        return model_name

    from huggingface_hub import snapshot_download
    from huggingface_hub.utils import LocalEntryNotFoundError

    debug_log("preparing pinned Whisper Turbo snapshot", "voice")
    snapshot = dict(
        repo_id="deepdml/faster-whisper-large-v3-turbo-ct2",
        revision="4df90f75321148c3a29a9e2351b7ddf8f5b115a8",
        allow_patterns=["config.json", "model.bin", "preprocessor_config.json",
                        "tokenizer.json", "vocabulary.json"],
    )
    # The Hub can return a partially downloaded directory in local-only mode.
    try:
        cached = snapshot_download(**snapshot, local_files_only=True)
    except LocalEntryNotFoundError:
        pass
    else:
        if all(os.path.isfile(os.path.join(cached, name)) for name in snapshot["allow_patterns"]):
            return cached
    if local_only:
        raise FileNotFoundError("Whisper snapshot incomplete")
    return snapshot_download(**snapshot)


def _get_mlx_model_repo(model_name: str) -> str:
    """Get the MLX Community HuggingFace repo for a Whisper model."""
    # Map standard model names to MLX Community repos
    model_map = {
        "tiny": "mlx-community/whisper-tiny-mlx",
        "tiny.en": "mlx-community/whisper-tiny.en-mlx",
        "base": "mlx-community/whisper-base-mlx",
        "base.en": "mlx-community/whisper-base.en-mlx",
        "small": "mlx-community/whisper-small-mlx",
        "small.en": "mlx-community/whisper-small.en-mlx",
        "medium": "mlx-community/whisper-medium-mlx",
        "medium.en": "mlx-community/whisper-medium.en-mlx",
        "large": "mlx-community/whisper-large-v3-mlx",
        "large-v2": "mlx-community/whisper-large-v2-mlx",
        "large-v3": "mlx-community/whisper-large-v3-mlx",
        "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    }
    return model_map.get(model_name, f"mlx-community/whisper-{model_name}-mlx")


def _clear_corrupted_whisper_cache(error_message: str) -> bool:
    """Clear a corrupted Whisper model cache directory.

    Parses the CTranslate2 error message to find the snapshot directory,
    then deletes the parent ``models--`` directory so the model can be
    re-downloaded cleanly (including blobs that may also be corrupt).

    Returns ``True`` if a cache directory was found and deleted.
    """
    import re
    import shutil

    # CTranslate2 error format:
    #   "Unable to open file 'model.bin' in model '/path/to/snapshots/hash'"
    match = re.search(
        r"unable to open file\s+'[^']+'\s+in model\s+'([^']+)'",
        error_message,
        re.IGNORECASE,
    )
    if not match:
        debug_log("could not parse cache path from error message", "voice")
        return False

    snapshot_path = match.group(1)

    # Walk up to the models-- directory
    # snapshot_path is e.g. .../models--Org--Name/snapshots/<hash>
    # We want to delete .../models--Org--Name entirely
    from pathlib import Path
    path = Path(snapshot_path)
    model_dir = None
    for parent in [path] + list(path.parents):
        if parent.name.startswith("models--"):
            model_dir = parent
            break

    if model_dir is None or not model_dir.is_dir():
        debug_log(f"could not locate models-- cache directory from: {snapshot_path}", "voice")
        return False

    try:
        shutil.rmtree(model_dir)
        debug_log(f"cleared corrupted Whisper cache: {model_dir}", "voice")
        return True
    except OSError as e:
        debug_log(f"failed to clear corrupted cache: {e}", "voice")
        return False



def _words(text: str) -> list:
    return re.findall(r"\w+", (text or "").lower(), re.UNICODE)


class _ReplySpeech:
    """The voice of one reply (``reply/streaming.Speech``): one utterance, opened by its first sentence."""

    def __init__(self, listener: "VoiceListener", turn: Optional[TurnLatency], flag: threading.Event) -> None:
        self._listener, self._turn, self._flag = listener, turn, flag
        self._utterance: Optional[Any] = None
        self._queued_sentences: list[str] = []
        self._stopped = False  # Stop came before there was anything to open

    @property
    def ready(self) -> bool:
        return self._listener.tts.ready

    @property
    def interrupted(self) -> bool:
        return self._stopped or (self._utterance is not None and self._utterance.interrupted)

    @property
    def spoken_text(self) -> str:
        return self._utterance.spoken_text if self._utterance is not None else ""

    def say(self, sentence: str) -> None:
        if self._utterance is not None:
            with self._listener._reply_lock:
                if self._listener._echo_reply is self._flag:
                    self._listener.echo_detector.track_tts_sentence(sentence)
                else:
                    self._queued_sentences.append(sentence)
        elif not self._stopped:
            self._utterance = self._listener._open_reply_speech(sentence, self._turn, self._flag, self)
            self._stopped = self._utterance is None
        if self._utterance is not None:
            self._utterance.append(sentence)

    def finish(self) -> None:
        if self._utterance is not None:
            self._utterance.finish()

    def cancel(self) -> None:
        if self._utterance is not None:
            self._utterance.cancel()
        else:
            self._stopped = True


class VoiceListener(threading.Thread):
    """Main voice listening thread that orchestrates all voice processing."""

    # Speech engaged only because an Autopilot session is on: the utterance being processed, and the request.
    _private_speech = False
    _session_only = False
    _request_session_only = False
    # Whether the request is the words heard, not a model's reading of them.
    _request_own_words = True
    _speaker_accepted = False
    _request_may_control = False

    # Diagnostics state; class defaults keep partially constructed listeners valid.
    _rolling = None
    _live_decoder = None
    _capture_owner = None
    _playback = None
    _mixed_playback = False
    _whisper_backend: Optional[str] = None  # "mlx" or "faster-whisper"
    _whisper_device: Optional[str] = None  # "cpu" or "cuda" (resolved from CTranslate2)
    _whisper_compute: Optional[str] = None  # CTranslate2 compute type that loaded
    _waits = None
    _progress = None
    _waiting_shown = False
    _stability = None
    _background_until = 0.0
    _last_voice_frame_time: float = 0.0  # Wall time of the latest voiced VAD frame
    _utterance_onset_time: float = 0.0  # Wall time the VAD heard the current utterance start
    _turn: Optional[TurnLatency] = None  # Latency marks for the turn being processed
    _speaker_verifier: Optional[Any] = None  # Set when speaker verification is on and enrolled
    _silero: Optional[Silero] = None  # Published once by the loader, fed only by the listener
    _wake_sound: Optional[Any] = None  # WakeSoundDetector once its models load (listener thread only)
    _wake_sound_at: Optional[float] = None  # Capture time of a wake word sound the transcript has not settled
    _WAKE_SOUND_SETTLE_SEC = 1.0  # a sound with no speech or transcript after it this long was not the wake word
    _WAKE_SOUND_MAX_WAIT_MARGIN_SEC = 5.0  # beyond the longest utterance, for a sound whose utterance was dropped
    _barge_in_fired = False  # TTS was ducked for the reply being spoken
    _barge_in_deadline = 0.0
    _barge_in_voiced_frames = 0
    _barge_in_next_check = 0
    _barge_in_passes = 0  # consecutive windows that scored as the owner
    _BARGE_IN_CONFIRMATIONS = 2  # windows in a row, so one lucky mixture cannot duck Jarvis

    _judge_pending: Optional[Future] = None
    _judging: Optional[_Judging] = None
    _held_transcripts: tuple[_TranscriptionResult, ...] = ()
    _MAX_HELD_TRANSCRIPTS = 8
    _dictation_generation = 0
    _dictation_is_active = False

    # Reply generation runs on one serial worker so the listener keeps hearing.
    _should_stop = False
    _reply_executor: Optional[ThreadPoolExecutor] = None
    _early_reply: Optional[tuple[str, EarlyReply]] = None
    _pending_replies: tuple = ()  # Cancel flags of replies queued or being generated
    _latest_spoken_reply: Optional[threading.Event] = None  # The reply most recently handed to TTS
    _echo_reply: Optional[threading.Event] = None  # The reply that reached playback
    _begun_reply: Optional[threading.Event] = None  # The pending reply already being spoken while it is written
    _voice_replies: tuple = ()  # (cancel flag, VoiceReply) until speech ends
    _reply_lock = threading.RLock()
    _engagement_lock = threading.RLock()  # Engagement starts and ends on listener and reply threads

    def __init__(self, db: "Database", cfg, tts: Optional[Any],
                 dialogue_memory: "DialogueMemory", *,
                 on_low_confidence: Optional[Callable[[LowConfidenceEvent], None]] = None):
        """
        Initialise voice listener.

        Args:
            db: Database instance for storage
            cfg: Configuration object
            tts: Text-to-speech engine (optional)
            dialogue_memory: Dialogue memory instance
            on_low_confidence: Optional per-segment rejection callback. Runs
                synchronously on the listener thread and must not block;
                consumers should enqueue work for their own thread if needed.
        """
        # Cancel flags of what an Autopilot session is saying or has queued
        self._session_speech: Any = weakref.WeakSet()
        super().__init__(daemon=True)
        self._init_startup_signals()
        self._waits: dict[threading.Event, _ReplyWait] = {}

        self.db = db
        self.cfg = cfg
        self.tts = tts
        self.dialogue_memory = dialogue_memory
        self.on_low_confidence = on_low_confidence
        self._last_model_use = time.monotonic()
        self._first_utterance = True  # Suppress turn separator before the very first transcription
        # The listener loop applies each worker result's detected language
        # before processing its transcript, so dispatched queries keep their
        # own locale even while later utterances are being transcribed.
        self._last_detected_language: Optional[str] = None

        # Audio processing components
        self._mlx_model_repo: Optional[str] = None  # For MLX backend
        self.model: Optional[Any] = None  # WhisperModel for faster-whisper, None for MLX
        self.transcribe_lock = threading.Lock()  # Shared lock for Whisper model access
        self._capture_owner = self._current_owner()
        self._queue_owner = self._capture_owner
        self._voice_workers = set()
        self._voice_workers_lock = threading.Lock()
        self._audio_q: queue.Queue = queue.Queue(maxsize=self._capture_backlog_blocks())
        self._transcription_jobs_q: queue.Queue = queue.Queue(maxsize=8)
        self._transcription_results_q: queue.Queue = queue.Queue()
        self._transcription_worker_thread: Optional[threading.Thread] = None
        self._pre_roll: deque = deque()

        # Audio callback monitoring (for debugging)
        self._callback_count = 0
        self._last_callback_log_time = 0
        self._pending_audio = None
        self._vad_error_logged = False
        self._reset_audio_health()

        # Voice activity detection
        self.is_speech_active = False
        self._silence_frames = 0
        self._utterance_frames: list = []
        self._frame_samples = 0
        self._samplerate = int(getattr(self.cfg, "sample_rate", 16000))
        self._vad: Optional = None

        # Initialise VAD if available
        if webrtcvad is not None and bool(getattr(self.cfg, "vad_enabled", True)):
            try:
                self._vad = webrtcvad.Vad(int(getattr(self.cfg, "vad_aggressiveness", 2)))
            except Exception:
                self._vad = None

        # Initialise modular components
        self.echo_detector = EchoDetector(
            echo_tolerance=float(getattr(self.cfg, "echo_tolerance", 0.3)),
            energy_spike_threshold=float(getattr(self.cfg, "echo_energy_threshold", 2.0))
        )

        self.state_manager = StateManager(
            hot_window_seconds=float(getattr(self.cfg, "hot_window_seconds", 3.0)),
            echo_tolerance=float(getattr(self.cfg, "echo_tolerance", 0.3)),
            voice_collect_seconds=float(getattr(self.cfg, "voice_collect_seconds", 1.0)),
            max_collect_seconds=float(getattr(self.cfg, "voice_max_collect_seconds", 60.0)),
            wake_wait_seconds=float(getattr(self.cfg, "voice_wake_wait_seconds", 4.5)),
        )

        # Energy tracking for echo detection
        self._recent_audio_energy: deque = deque(maxlen=50)

        # Audio-level wake word detection timestamp
        self._wake_timestamp: Optional[float] = None
        # Whether the request being collected or dispatched was addressed with the wake word (or the orb)
        # rather than engaged only by the hot window; short fast routes need it.
        self._request_addressed = True

        # Rolling transcript buffer for context-aware processing
        # Used for both retention and context passed to intent judge
        self._buffer_duration = float(getattr(self.cfg, "transcript_buffer_duration_sec", 120.0))
        self._transcript_buffer = TranscriptBuffer(max_duration_sec=self._buffer_duration)
        debug_log(f"transcript buffer initialised ({self._buffer_duration}s)", "voice")

        # Intent judge (full context, larger model) - always used when available
        self._intent_judge = create_intent_judge(self.cfg)
        if self._intent_judge is not None:
            debug_log(f"intent judge initialised (model: {self._intent_judge.config.model})", "voice")
        else:
            debug_log("intent judge unavailable, using simple wake word detection", "voice")

        self._engaged = False

        # Speaker verification: None unless enabled, enrolled and loadable.
        self._speaker_verifier = create_verifier(self.cfg)
        self._barge_in_reset()

    # Allow a bounded capture backlog for short stalls on the listener thread.
    _CAPTURE_BACKLOG_MARGIN_SEC = 2.0
    _CAPTURE_BACKLOG_MAX_JUDGE_SEC = 30.0
    _CAPTURE_BACKLOG_MIN_BLOCKS = 64

    def _capture_backlog_blocks(self) -> int:
        """Capture blocks the audio queue holds while the listener is busy."""
        try:
            frame_ms = int(getattr(self.cfg, "vad_frame_ms", 20))
        except (TypeError, ValueError):
            frame_ms = 20
        if frame_ms not in (10, 20, 30):
            frame_ms = 20
        try:
            judge_sec = float(getattr(self.cfg, "intent_judge_timeout_sec", 6.0))
        except (TypeError, ValueError):
            judge_sec = 6.0
        judge_sec = min(max(judge_sec, 0.0), self._CAPTURE_BACKLOG_MAX_JUDGE_SEC)
        backlog_ms = (judge_sec + self._CAPTURE_BACKLOG_MARGIN_SEC) * 1000
        blocks = max(self._CAPTURE_BACKLOG_MIN_BLOCKS, int(-(-backlog_ms // frame_ms)))
        debug_log(f"capture queue holds {blocks} blocks ({blocks * frame_ms / 1000:.1f}s of audio)", "voice")
        return blocks

    def stop(self) -> None:
        """Stop the voice listener."""
        from ..reply.cancellation import stop_request
        from ..tools.confirmation import get_confirmation_store
        with self._reply_lock:
            if edit := get_confirmation_store().selection_stop_event():
                stop_request(edit)
            self._should_stop = True
            if self._progress:
                self._progress.stop()
            for cancelled in self._pending_replies:
                stop_request(cancelled)
            if any(reply.opened for _, reply in self._voice_replies):
                self._silence()  # speech may outlive the worker that stored the answer
            self._pending_replies = ()
            executor, self._reply_executor = self._reply_executor, None
        self._finish_judge()
        self._finish_voice_workers()
        self.state_manager.stop()
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        self._end_engagement()

    @property
    def _dictation_active(self) -> bool:
        return self._dictation_is_active

    @_dictation_active.setter
    def _dictation_active(self, active: bool) -> None:
        if active and not self._dictation_is_active:
            self._dictation_generation += 1
            self._cancel_judge()
        self._dictation_is_active = active

    def _start_engagement(self) -> bool:
        """Mark that Jarvis has been engaged and is working on the user's speech.

        Returns whether this call started the engagement (False when one was
        already in progress or TTS is speaking).
        """
        with self._engagement_lock:
            if self._engaged or (self.tts is not None and self.tts.is_speaking()):
                return False
            self._engaged = True
            return True

    def _engage_early(self, reason: str) -> bool:
        """Acknowledge an engaged utterance before it is judged; returns whether it started the engagement.

        An engagement already in progress (a request being collected or a reply
        being generated) keeps its face, so speech heard meanwhile never shows
        LISTENING over THINKING.
        """
        started = self._start_engagement()
        if started:
            self._set_face_state_listening()
        debug_log(f"early engagement: {reason}" + ("" if started else " (engagement already in progress)"), "voice")
        return started

    def _end_own_engagement(self, engaged_here: bool) -> None:
        """End the engagement only when this utterance started it."""
        if engaged_here:
            self._end_engagement()
        elif self._is_engaged():
            debug_log("utterance not taken; the engagement in progress continues", "voice")

    def _end_engagement(self) -> None:
        """End the engagement and revert face state to IDLE."""
        with self._engagement_lock:
            if not self._engaged:
                return
            self._engaged = False
        set_state(AssistantState.IDLE)

    def _is_engaged(self) -> bool:
        """Check whether an engagement is in progress."""
        return self._engaged

    def _set_face_state_listening(self) -> None:
        """Set the assistant state to LISTENING."""
        set_state(AssistantState.LISTENING)

    def _tts_rate(self) -> float:
        """Speech rate in words per minute for echo timing; an empty setting uses the default."""
        rate = getattr(self.cfg, "tts_rate", None)
        if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0:
            return float(rate)
        from ..config import get_default_config
        return float(get_default_config()["tts_rate"])

    def track_tts_start(self, tts_text: str, private_sources=()) -> None:
        """Called when TTS starts speaking."""
        if self.tts and self.tts.enabled:
            # Calculate baseline energy from recent audio samples
            baseline_energy = 0.0045  # default
            if self._recent_audio_energy:
                baseline_energy = sum(self._recent_audio_energy) / len(self._recent_audio_energy)

            from ..autopilot import session
            sources = getattr(getattr(self, "dialogue_memory", None), "sources_for_text", None)
            self._private_speech = (session.active() or session.PRIVATE_SOURCE in private_sources
                                    or bool(sources and session.PRIVATE_SOURCE in sources(tts_text)))
            self.echo_detector.track_tts_start(tts_text, baseline_energy, private=self._private_speech)
            self._barge_in_settle()

    def _unspoken_replies(self) -> bool:
        """Whether a reply is queued or being generated that has not started to be spoken."""
        return any(flag is not self._begun_reply for flag in self._pending_replies)

    def _reply_that_follows(self, spoken: threading.Event) -> Optional[str]:
        """Whether another reply follows ``spoken``: "queued" when one was handed to TTS
        after it, "generating" when one is queued for or running on the reply worker,
        None when ``spoken`` is the last. Stopped replies do not count."""
        with self._reply_lock:
            latest = self._latest_spoken_reply
            generating = any(flag is not spoken and flag is not self._begun_reply and not flag.is_set()
                             for flag in self._pending_replies)
        if latest is not None and latest is not spoken and not latest.is_set():
            return "queued"
        if generating:
            return "generating"
        return None

    def activate_hot_window(self, spoken: Optional[threading.Event] = None, *, played: bool = True) -> None:
        """Activate hot window after TTS completion.

        ``spoken`` identifies the reply that finished. When another reply
        follows it, that reply arms the hot window instead and the face is left
        to it (THINKING while it is still being generated).
        """
        debug_log("TTS completed, checking hot window activation", "voice")

        # Track TTS finish time for echo detection, with or without a hot window
        with self._reply_lock:
            if spoken is None or self._echo_reply is spoken:
                self.echo_detector.track_tts_finish()
                self._echo_reply = None

        follows = None
        if spoken is not None:
            follows = self._reply_that_follows(spoken)
            with self._reply_lock:
                self._voice_replies = tuple(entry for entry in self._voice_replies if entry[0] is not spoken)
                if self._latest_spoken_reply is spoken:
                    self._latest_spoken_reply = None
        if follows is not None:
            debug_log(f"another reply follows ({follows}); the hot window waits for the last one", "voice")
            if follows == "generating" and not self.state_manager.is_collecting():
                set_state(AssistantState.THINKING)
            return

        if not played or not self.cfg.hot_window_enabled:
            debug_log("no follow-up window, back to wake word mode", "voice")
            if not self.state_manager.is_collecting():  # a request heard over the reply keeps LISTENING
                set_state(AssistantState.IDLE)
            return

        # Schedule delayed hot window activation
        debug_log(f"scheduling hot window activation (echo_tolerance={self.state_manager.echo_tolerance}s, hot_window={self.state_manager.hot_window_seconds}s)", "voice")
        self.state_manager.schedule_hot_window_activation(self.cfg.voice_debug)

    def _process_transcript(self, text: str, utterance_energy: float = 0.0, utterance_start_time: float = 0.0, utterance_end_time: float = 0.0, *, captured_during_tts: bool, captured_tts_start_time: float, speaker_rejected: bool = False, voice_onset_time: float = 0.0, speaker_accepted: bool = False, live=None) -> None:
        """
        Process a transcript from speech recognition.

        Args:
            text: Transcribed text from audio
            utterance_energy: Pre-calculated energy from the utterance frames
            speaker_rejected: The voice was confidently not the owner's; the text
                stays in the transcript buffer as context but cannot engage Jarvis
            voice_onset_time: When the VAD heard voice; ``utterance_start_time``
                is backdated by the pre-roll. Decides whether the speech could
                hold echo (the start time when unknown).
        """
        if not text or not text.strip():
            self._check_query_timeout()
            return

        text_lower = text.strip().lower()

        if speaker_rejected:
            if (service := autopilot.get_service()) is not None and service.active:
                from .rolling import hand_back
                query = extract_query_after_wake(text_lower, getattr(self.cfg, "wake_word", "jarvis"),
                                                 list(getattr(self.cfg, "wake_aliases", [])))
                if self._is_bare_stop(query):
                    service.stop("stop phrase")
                else:
                    hand_back(service, query, self._last_detected_language)
            debug_log("utterance ignored: not the owner's voice", "voice")
            print("  🔇 Heard another voice (ignored)", flush=True)
            self._wake_timestamp = None
            self.state_manager.check_hot_window_expiry(self.cfg.voice_debug)
            return

        # Reset wake timestamp — it must reflect only the current utterance.
        # If this utterance contains a wake word, the early engagement check below
        # will set it. Without this reset, a prior rejected wake-worded
        # utterance would vouch for subsequent unrelated utterances via the
        # `_wake_timestamp is not None` guard in the intent-judge accept path.
        self._wake_timestamp = None

        start_time_str = datetime.fromtimestamp(utterance_start_time).strftime('%H:%M:%S.%f')[:-3] if utterance_start_time > 0 else "N/A"
        end_time_str = datetime.fromtimestamp(utterance_end_time).strftime('%H:%M:%S.%f')[:-3] if utterance_end_time > 0 else "N/A"
        debug_log(f"utterance from {start_time_str} to {end_time_str}", "voice")

        # A queued transcript keeps the TTS context from audio capture.
        received_during_tts = captured_during_tts
        spoken = self._latest_spoken_reply
        same_tts_context = self.echo_detector._tts_start_time == captured_tts_start_time
        active_tts_overlapped = (
            received_during_tts
            and bool(self.tts and self.tts.is_speaking())
            and same_tts_context
        )

        # A stop spoken while Jarvis talks is honoured whether or not playback
        # has ended by the time Whisper finishes, before any echo check can
        # mistake a short "stop" for Jarvis's own words. A later reply that
        # started since the capture is not stopped by it.
        if (received_during_tts and same_tts_context and self.tts and self.tts.enabled
                and self._is_spoken_stop(text_lower, utterance_start_time)):
            debug_log("stop command heard during TTS", "voice")
            self._transcript_buffer.mark_segment_processed(text_lower)
            self._stop_after_spoken_stop(captured_tts_start_time, spoken)
            return

        # Echo is acoustic: only speech captured while the reply played, or
        # starting within echo_tolerance of its end, can hold Jarvis's own
        # voice. Later speech is never treated as echo, even when it repeats
        # words of the reply ("yes" to "... say yes or no"). The voice onset is
        # used, not the start backdated by the VAD pre-roll: speech flagged as
        # captured during TTS only because its pre-roll reaches back into the
        # echo window holds no echo. When the end of the reply in this context
        # is not known, the speech counts as possible echo.
        onset = voice_onset_time if voice_onset_time > 0 else utterance_start_time
        same_context_finish = self.echo_detector._last_tts_finish_time if same_tts_context else 0.0
        reply_end_known = same_context_finish > 0 and same_context_finish >= self.echo_detector._tts_start_time
        reply_end_unknown = same_tts_context and bool(self.echo_detector._last_tts_text) and not reply_end_known
        voice_after_echo_window = (
            reply_end_known and onset > 0
            and onset >= same_context_finish + self.echo_detector.echo_tolerance
        )
        echo_possible = (
            onset <= 0
            or reply_end_unknown
            or (received_during_tts and not voice_after_echo_window)
            or (same_context_finish > 0
                and onset < same_context_finish + self.echo_detector.echo_tolerance)
        )
        # The reply text that echo checks compare against; empty when echo is impossible.
        echo_reference = (self.echo_detector._last_tts_text or "") if (same_tts_context and echo_possible) else ""

        # Whether this utterance started the engagement in progress, so a later
        # rejection ends only its own engagement, never a reply being worked on.
        engaged_here = False

        # Only audio pinned to the visible session at onset can direct Control without the name or
        # a recognised owner. This does not open a follow-up window or authorise an answer.
        from ..autopilot import session as _autopilot
        autopilot_active, controlling = _autopilot.active(), _autopilot.in_control()
        autopilot_on = autopilot_active and (live is not None or not controlling or speaker_accepted)

        if controlling:
            from ..autopilot.answers import answer
            query = extract_query_after_wake(text_lower, self.cfg.wake_word, list(self.cfg.wake_aliases))
            if (not self._is_bare_stop(query)
                    and answer(self, live, query, onset, utterance_end_time, echo_possible or received_during_tts,
                               speaker_accepted)):
                return
        elif not autopilot_active and self._answer_question(text_lower, onset, utterance_end_time, speaker_accepted):
            return

        # --- Early echo check + early engagement ---
        # Check for echo BEFORE starting engagement and BEFORE intent judge.
        # Echo neither starts an engagement nor extends the hot window.
        # Audio captured while TTS played but transcribed after it ended (slow
        # CPU Whisper) gets the same check: the during-TTS echo check below
        # only covers transcripts that arrive while TTS is still playing.
        # Wake detection runs for every utterance, including one heard while an
        # earlier request is still collected or its reply generated.
        if not active_tts_overlapped:
            in_hot_window = self.state_manager.was_speech_during_hot_window(
                utterance_start_time, utterance_end_time
            )
            if in_hot_window and not echo_possible:
                debug_log("speech started after the echo window; no echo check", "voice")
            # A fragment of a request being collected gets the same check, so
            # echo never joins the request.
            if (in_hot_window or autopilot_on or received_during_tts
                    or self.state_manager.is_collecting()) and echo_possible:
                # Fuzzy echo check — instant, no intent judge needed.
                # Only catches pure echo (transcript ≈ TTS text). Mixed
                # echo+speech chunks (user spoke over echo) go to the
                # intent judge which can extract the user's speech.
                last_tts_text = echo_reference
                if last_tts_text:
                    echo_score = fuzz.partial_ratio(
                        text_lower, last_tts_text.lower()
                    )
                    tts_words = len(last_tts_text.split())
                    text_words = len(text_lower.split())
                    is_pure_echo = (
                        echo_score >= 70
                        and text_words <= max(tts_words * 1.3, tts_words + 3)
                    )
                    if is_pure_echo:
                        # Before rejecting, try to salvage user speech appended
                        # after the echo prefix. Whisper commonly merges the tail
                        # of TTS echo with the user's follow-up into a single
                        # transcript; without salvage, the user's real speech
                        # would be dropped before the intent judge ever sees it.
                        # Try exact-word cleanup first (cheapest, most precise),
                        # then fall back to the rightmost-boundary scan which
                        # handles Whisper mis-transcriptions at the echo/speech
                        # join ("explores" → "laws") that exact matching can't.
                        salvaged = self.echo_detector.cleanup_leading_echo(text_lower)
                        if salvaged == text_lower:
                            salvaged_alt = self.echo_detector.salvage_after_echo_tail(text_lower)
                            if salvaged_alt:
                                salvaged = salvaged_alt
                        # Require ≥ min_salvage_words to avoid treating Whisper's
                        # echo-tail hallucinations ("…regions like Steneti") as
                        # genuine user speech. The threshold lives on the echo
                        # detector so every salvage site shares one policy.
                        min_words = self.echo_detector.min_salvage_words
                        if (salvaged != text_lower
                                and len(salvaged.split()) >= min_words):
                            debug_log("salvaged user speech after echo", "voice")
                            preview = salvaged[:60] + ("..." if len(salvaged) > 60 else "")
                            if live is None:
                                print(f'  ✂️ Stripped echo prefix, kept: "{preview}"', flush=True)
                                self._transcript_buffer.update_last_segment_text(salvaged)
                            # text_lower now carries the salvaged query — the rest
                            # of _process_transcript reads from this variable.
                            text_lower = salvaged
                        else:
                            debug_log(f"early echo rejection (score={echo_score})", "voice")
                            if live is None:
                                self._show_echo(text_lower)
                            return

            if received_during_tts or live is not None:
                # Non-echo speech captured during TTS goes to the intent judge
                # below without early engagement.
                pass
            elif in_hot_window:
                # Non-echo (or salvaged) in hot window — start engagement
                engaged_here = self._engage_early("hot window active")
            else:
                # Not in hot window — check for wake word
                wake_word = getattr(self.cfg, "wake_word", "jarvis")
                aliases = list(set(getattr(self.cfg, "wake_aliases", [])) | {wake_word})
                fuzzy_ratio = float(getattr(self.cfg, "wake_fuzzy_ratio", 0.78))
                if is_wake_word_detected(text_lower, wake_word, aliases, fuzzy_ratio):
                    self._wake_timestamp = utterance_start_time
                    engaged_here = self._engage_early("wake word detected")
                elif autopilot_on:
                    engaged_here = self._engage_early("autopilot session")

        # Echo rejection — only while TTS is actively playing.
        # After TTS finishes, the intent judge handles everything (echo detection,
        # hot window follow-ups, etc.) using full transcript context + last TTS text.
        if self.tts and self.tts.enabled and active_tts_overlapped:
            # Echo rejection during active TTS
            should_reject = self.echo_detector.should_reject_as_echo(
                text_lower, utterance_energy, True,
                self._tts_rate(), utterance_start_time
            )
            if should_reject:
                # Try to salvage user speech appended after echo
                salvaged = self.echo_detector.cleanup_leading_echo_during_tts(
                    text_lower,
                    self._tts_rate(),
                    utterance_start_time,
                )
                min_words = self.echo_detector.min_salvage_words
                if (salvaged and salvaged.strip() and salvaged != text_lower
                        and len(salvaged.split()) >= min_words):
                    debug_log("salvaged speech during TTS", "voice")
                    if live is None:
                        self._transcript_buffer.update_last_segment_text(salvaged)
                    text_lower = salvaged
                else:
                    debug_log("echo rejected during TTS", "echo")
                    if live is None:
                        self._show_echo(text_lower)
                    return

        # Salvage user speech from merged echo+speech chunks.
        # When Whisper delivers a single transcript containing TTS echo followed by
        # user speech (e.g. "I can only provide... Well you can search for it"), the
        # echo portion was captured during TTS but the transcript arrives after TTS
        # finishes. Try to strip the leading echo and use just the user's speech.
        # Skip entirely if there's no prior TTS — nothing to match against.
        last_tts_text_for_salvage = self.echo_detector._last_tts_text if same_tts_context else ""
        last_tts_finish = self.echo_detector._last_tts_finish_time if same_tts_context else 0.0
        # Use echo_tolerance as buffer — speaker/mic latency means the utterance
        # may start slightly after TTS finish yet still contain the echo.
        echo_tol = self.echo_detector.echo_tolerance
        if (last_tts_text_for_salvage and last_tts_finish > 0
                and utterance_start_time > 0
                and utterance_start_time < last_tts_finish + echo_tol):
            salvaged = self.echo_detector._salvage_suffix_from_echo(
                text_lower,
                self._tts_rate(),
                utterance_start_time,
            )
            # If the prefix-based salvage fails or truncates too aggressively
            # (Whisper-mangled echo boundary → exact cleanup misses; fuzzy
            # prefix iteration prefers shortest suffix), fall through to the
            # rightmost-boundary scan which recovers the full follow-up.
            boundary_salvaged = self.echo_detector.salvage_after_echo_tail(text_lower)
            if boundary_salvaged and (
                salvaged is None or salvaged == text_lower
                or len(boundary_salvaged.split()) > len(salvaged.split())
            ):
                salvaged = boundary_salvaged
            min_words = self.echo_detector.min_salvage_words
            if (salvaged and salvaged.strip() and salvaged != text_lower
                    and len(salvaged.split()) >= min_words):
                debug_log("salvaged speech after TTS", "voice")
                if live is None:
                    self._transcript_buffer.update_last_segment_text(salvaged)
                text_lower = salvaged

        # Check hot window expiry
        self.state_manager.check_hot_window_expiry(self.cfg.voice_debug)

        # A Control answer has its own capture and playback checks above. Keep all other confirmations gated.
        self._speaker_accepted = speaker_accepted
        if (autopilot_active or getattr(self.cfg, "autopilot_enabled", False) is True) and self._wake_timestamp is None:
            # The normal hot window can skip wake detection. It confers no Control authority.
            name = getattr(self.cfg, "wake_word", "jarvis")
            aliases = list(set(getattr(self.cfg, "wake_aliases", [])) | {name})
            if is_wake_word_detected(text_lower, name, aliases, float(getattr(self.cfg, "wake_fuzzy_ratio", 0.78))):
                self._wake_timestamp = utterance_start_time
        self._session_only = autopilot_active and self._wake_timestamp is None and not speaker_accepted
        # A stop phrase alone ends the session whatever else it answers. The words Jarvis is saying do not: a stop
        # captured while it spoke was judged above, before the echo checks.
        if autopilot_active and not (received_during_tts and same_tts_context) and self._is_bare_stop(
                extract_query_after_wake(text_lower, getattr(self.cfg, "wake_word", "jarvis"),
                                         list(getattr(self.cfg, "wake_aliases", [])))):
            _autopilot.stop("stop phrase")

        # Intent judge handles utterances that need conversational interpretation.
        # Gets full transcript context, last TTS text, and hot window state.
        # Handles: echo detection, wake word queries, hot window follow-ups.
        # During active TTS, skip short utterances (<=3 words) as those are
        # handled by stop command detection above.
        is_speaking_now = active_tts_overlapped

        # Determine if this could be a hot window follow-up.
        # Only use formal hot window state — no time-based grace period.
        # The state manager already handles the timing (echo_tolerance
        # delay before activation, hot_window_seconds before expiry).
        # A generous grace period caused false hot window claims after
        # the user had already seen "Returning to wake word mode".
        hot_window_open = self.state_manager.was_speech_during_hot_window(
            utterance_start_time, utterance_end_time
        )
        could_be_hot_window = hot_window_open or autopilot_on

        # While a request is being collected or its reply generated (a voice
        # reply on the reply worker, a background bridge request or a routine,
        # from either voice or chat), a spoken stop addressed with the wake word
        # or in the hot window cancels it here rather than joining or queueing
        # behind it; a routine stops between steps. During an Autopilot session it needs neither, and ends the
        # session too.
        from ..bridge import runtime as _bridge_runtime
        from ..routines import runner as _routines
        _collecting = self.state_manager.is_collecting()
        pending = self._pending_replies
        from ..tools.confirmation import get_confirmation_store
        if (autopilot_active or pending or _collecting or _bridge_runtime.request_active() or _routines.is_running()
                or get_confirmation_store().selection_stop_event()):
            _wake_word = getattr(self.cfg, 'wake_word', 'jarvis')
            _aliases = list(getattr(self.cfg, 'wake_aliases', []))
            _addressed = (
                self._wake_timestamp is not None
                or hot_window_open
                or (autopilot_active and not _autopilot.active())  # the stop that has just ended the session
                or is_wake_word_detected(
                    text_lower, _wake_word, list(set(_aliases) | {_wake_word}),
                    float(getattr(self.cfg, "wake_fuzzy_ratio", 0.78)))
            )
            if _addressed:
                _stop_query = extract_query_after_wake(text_lower, _wake_word, _aliases)
                if self._is_bare_stop(_stop_query):
                    if autopilot_active and not _autopilot.active():
                        # The stop that ends the session also refuses what Jarvis was asking about.
                        self._handle_pending_confirmation(text_lower, utterance_start_time, utterance_end_time)
                    if _collecting:
                        self.state_manager.clear_collection()
                    self._stop_reply_in_progress(collected=_collecting, pending=pending)
                    self._transcript_buffer.mark_segment_processed(text_lower)
                    return

        # A stop for a running request must not answer an unrelated pending question.
        if live is not None:
            from .rolling import finish
            finish(self, live, text_lower, onset, utterance_end_time)
            return
        if controlling and self._session_only:
            self._transcript_buffer.mark_segment_processed(text_lower)
            self._end_own_engagement(engaged_here)
            return
        if not self._session_only and self._handle_pending_confirmation(text_lower, onset, utterance_end_time):
            return

        # A complete routine command reuses normal dispatch, output and query lock.
        # Active/queued TTS and collection fragments need the existing judge path.
        # Speech nobody addressed to Jarvis is offered only the routes marked ambient (a bare "click" while gesture
        # snapping runs).
        if (not received_during_tts and not is_speaking_now
                and not self.state_manager.is_collecting()):
            from ..fastpath.dispatcher import match_command
            wake_word = getattr(self.cfg, 'wake_word', 'jarvis')
            aliases = list(getattr(self.cfg, 'wake_aliases', []))
            fast_query = extract_query_after_wake(text_lower, wake_word, aliases)
            addressed = self._wake_timestamp is not None
            ambient = not addressed and not could_be_hot_window
            # Never while Jarvis speaks: its own voice must not be taken for a command.
            jarvis_speaking = bool(self.tts and self.tts.is_speaking())
            fast_match = None if ambient and jarvis_speaking else match_command(
                fast_query, self.cfg, self._last_detected_language, addressed=addressed, ambient=ambient)
            if fast_match is not None:
                self._request_addressed = addressed
                self._request_may_control = addressed or speaker_accepted
                self._request_session_only = self._session_only
                self._request_own_words = True
                debug_log(f'FAST_ROUTE voice family={fast_match.family} tool={fast_match.tool_name}; judge and collection skipped', 'routing')
                self._mark_turn("fast-command match")
                self.state_manager.cancel_hot_window_activation()
                # The window's speech is answered; its expiry must not reset the face mid-reply.
                self.state_manager.close_hot_window()
                self._transcript_buffer.mark_segment_processed(text_lower)
                self._dispatch_query(fast_query)
                return

        # A bare wake word carries no request, so there is nothing for the judge to extract.
        # Small judges invent one from the name alone ("Jarvis?" -> "what is Jarvis?"), so
        # wait for the request instead of asking them.
        bare_wake = getattr(self.cfg, "wake_word", "jarvis")
        bare_aliases = list(set(getattr(self.cfg, "wake_aliases", [])) | {bare_wake})
        if is_bare_wake_word(text_lower, bare_wake, bare_aliases):
            debug_log("bare wake word: waiting for the request without the intent judge", "voice")
            self._begin_collection("", text_lower)
            return

        # Use the upgraded intent judge if available (with full transcript context)
        # Allow during TTS for longer utterances (>3 words) that might be user responses
        # A short utterance holding a stop phrase with other words ("please stop",
        # "stop the music") is not a bare stop, so the judge decides it.
        word_count = len(text_lower.split())
        holds_stop_phrase = self._without_phrases(text_lower, self._stop_commands()) != text_lower
        skip_intent_judge_during_tts = is_speaking_now and word_count <= 3 and not holds_stop_phrase

        has_engagement_signal = (
            self._wake_timestamp is not None
            or could_be_hot_window
            or is_speaking_now
        )

        # A request to Control that says Jarvis's name needs no judging, and it is waiting to be done.
        plain_request = controlling and self._wake_timestamp is not None and not is_speaking_now
        if not has_engagement_signal:
            debug_log("skipping intent judge for ambient speech", "voice")

        decide = functools.partial(
            self._apply_intent, text_lower=text_lower, could_be_hot_window=could_be_hot_window,
            hot_window_open=hot_window_open, echo_reference=echo_reference, engaged_here=engaged_here,
            received_during_tts=received_during_tts,
            active_tts_overlapped=active_tts_overlapped, captured_tts_start_time=captured_tts_start_time,
            spoken=spoken, utterance_start_time=utterance_start_time,
            last_finish=same_context_finish, skip=skip_intent_judge_during_tts,
        )
        judge = self._intent_judge
        if (not skip_intent_judge_during_tts and has_engagement_signal and not plain_request
                and judge is not None and judge.available):
            segments = self._transcript_buffer.get_last_seconds(self._buffer_duration)
            if autopilot_active or self._private_speech:
                segments = [s for s in segments if not s.is_during_tts]
            call = functools.partial(
                judge.judge, segments=segments,
                wake_timestamp=self._wake_timestamp,
                last_tts_text=(self.echo_detector._last_tts_text or "")
                if same_tts_context and not autopilot_active and not self._private_speech else "",
                last_tts_finish_time=same_context_finish, in_hot_window=could_be_hot_window,
                current_text=text_lower,
            )
            with self._reply_lock:
                if self._should_stop or self._dictation_active:
                    return
                if self._judge_pending is not None and not self._judge_pending.done():
                    # A transport ignoring cancellation still owns the single slot.
                    debug_log("intent judge still busy, using fallback", "voice")
                    decide(None, judged=False)
                    return
                cancel = threading.Event()
                started = time.perf_counter()
                ready = (getattr(self.cfg, "early_cloud_requests", False) is True
                         and self._wake_timestamp is not None and self._turn is not None
                         and not could_be_hot_window and not received_during_tts and not self._speech_pending())
                limit = float(getattr(self.cfg, "intent_judge_timeout_sec", 6.0))
                leading = _leading_request(text, bare_aliases)
                if (leading and self._wake_timestamp is not None and not holds_stop_phrase
                        and not received_during_tts and not could_be_hot_window and not autopilot_active):
                    limit = min(limit, .35)
                future = Future()
                # A stuck native transport must not hold interpreter shutdown open.
                worker = threading.Thread(target=lambda: future.set_result(_judge(call, cancel)),
                                          name="jarvis-judge", daemon=True)
                worker.start()
                self._judge_pending = future
                self._judging = _Judging(future, cancel, started, decide, engaged_here, started + limit)
                if (ready and engaged_here
                        and not holds_stop_phrase and not _collecting and not self._reply_active()
                        and (speaker_accepted or (self._speaker_verifier is None
                                                 and getattr(self.cfg, "speaker_verification", "off") == "off"))):
                    self._prepare_reply(text, bare_aliases)
            debug_log("intent judge submitted", "voice")
            return
        decide(None, judged=False)

    def _apply_intent(self, intent_judgment, *, text_lower, could_be_hot_window, hot_window_open, echo_reference,
                      engaged_here, received_during_tts, active_tts_overlapped, captured_tts_start_time,
                      spoken, utterance_start_time, last_finish, skip, judged=True, expired=False):
        """Apply a verdict or the unavailable-judge fallback on the listener thread. ``could_be_hot_window`` is also
        true during an Autopilot session; only in a real hot window (``hot_window_open``) is a "not directed"
        overridden."""
        if self._early_reply is not None and not expired and (
            not intent_judgment or not intent_judgment.directed or intent_judgment.stop
            or intent_judgment.query != self._early_reply[0]
        ):
            self._cancel_early()
        if intent_judgment is None:
            if judged or (not skip and could_be_hot_window):
                judge = self._intent_judge
                reason = "not configured" if judge is None else getattr(judge, "last_failure_reason", "")
                if expired:
                    reason = "time limit reached, using the words heard"
                if not reason:
                    reason = "no segments or unavailable" if judged else "backing off after an error"
                print(f"  🧠 Intent judge: unavailable ({reason})", flush=True)
                debug_log("intent judge unavailable, using fallback", "voice")
                if could_be_hot_window and self._accept_hot_window_without_judge(text_lower, echo_reference):
                    return
        else:
            verdict = intent_judgment
            mode = "hot window" if could_be_hot_window else "wake word"
            if verdict.directed:
                print(f'  🧠 Intent ({mode}): directed → "{verdict.query or text_lower}"', flush=True)
            else:
                print(f"  🧠 Intent ({mode}): not directed ({verdict.reasoning})", flush=True)
            if verdict.stop and active_tts_overlapped:
                self._stop_after_spoken_stop(captured_tts_start_time, spoken)
                return

            name = getattr(self.cfg, "wake_word", "jarvis")
            aliases = getattr(self.cfg, "wake_aliases", [])
            high = verdict.confidence == "high"
            directed = verdict.directed and (verdict.query or high)
            echo_claim = not verdict.directed and high and "echo" in (verdict.reasoning or "").lower()
            if echo_claim:
                # The acoustic check already cleared this speech. Allow a short
                # grace period for an utterance on the edge of a follow-up window.
                end = last_finish + self.state_manager.hot_window_seconds
                if (not self._session_only and utterance_start_time > 0 and end > 0
                        and 0 <= utterance_start_time - end < 2.0):
                    self._begin_collection(text_lower, text_lower)
                    return
            if could_be_hot_window and (directed or (high and hot_window_open)):
                # A pure echo cannot be rescued by an invented query.
                reference = echo_reference.lower()
                words = len(reference.split())
                if (reference and len(text_lower.split()) <= max(words * 1.3, words + 3)
                        and fuzz.partial_ratio(text_lower, reference) >= 70
                        and not (directed and verdict.query
                                 and fuzz.partial_ratio(verdict.query.lower(), reference) < 70
                                 and fuzz.partial_ratio(verdict.query.lower(), text_lower) >= 70)):
                    debug_log("hot window echo confirmed", "voice")
                    if directed:
                        self._show_echo(text_lower)
                    self._end_own_engagement(engaged_here)
                    return
                query = (verdict.query or "").strip() if directed else ""
                if not directed:
                    detail = " (mixed echo+speech)" if echo_claim else ""
                    print(f"  🧠 Intent override: accepting hot window speech{detail}", flush=True)
                self._begin_collection(query or text_lower, text_lower)
                return
            has_wake = is_wake_word_detected(text_lower, name, aliases)
            if directed:
                if self._wake_timestamp is not None or has_wake:
                    self._begin_collection(verdict.query or text_lower, text_lower)
                    return
                print("  🧠 Intent override: no wake word found, ignoring", flush=True)
            # A small judge can reject speech addressed to Jarvis. A genuine
            # name still goes through the ordinary wake-word fallback below.
            if not verdict.directed and high and not echo_claim and not has_wake:
                self._end_own_engagement(engaged_here)
                return

        # Priority 4: Wake word detection (fallback when intent judge unavailable/inconclusive)
        wake_word = getattr(self.cfg, "wake_word", "jarvis")
        aliases = set(getattr(self.cfg, "wake_aliases", [])) | {wake_word}
        fuzzy_ratio = float(getattr(self.cfg, "wake_fuzzy_ratio", 0.78))

        wake_detected = is_wake_word_detected(text_lower, wake_word, list(aliases), fuzzy_ratio)
        debug_log(f"wake word check: {wake_detected}", "voice")

        if wake_detected:
            # Cancel any pending hot window activation when new query starts
            query_fragment = extract_query_after_wake(text_lower, wake_word, list(aliases))
            if expired and self._early_reply and self._early_reply[0].lower() == query_fragment:
                # Keep the original case of the literal request we already sent.
                query_fragment = self._early_reply[0]
            self._begin_collection(query_fragment, text_lower)
            return

        # Priority 5: Collection mode handling
        if self.state_manager.is_collecting():
            speech_end = self._turn.speech_end if self._turn is not None else None
            self.state_manager.add_to_collection(text_lower, last_voice_time=speech_end)
            return

        self._end_own_engagement(engaged_here)
        debug_log("input ignored during TTS" if received_during_tts else "input ignored (no wake word)", "voice")
        if received_during_tts:
            preview = text_lower[:50] + ("..." if len(text_lower) > 50 else "")
            print(f'  ⏳ Heard during TTS (waiting for hot window): "{preview}"', flush=True)

    def _answer_question(self, text_lower: str, onset: float, end: float, speaker_accepted: bool) -> bool:
        """A plain yes or no to the question Jarvis asked aloud, before any echo check can take it for Jarvis's own."""
        from ..tools.confirmation import get_confirmation_store
        if (not get_confirmation_store().has_pending_voice()
                or self.state_manager.is_collecting() and self.state_manager.get_pending_query()):
            return False
        from .spoken_answers import answer
        name = getattr(self.cfg, "wake_word", "jarvis")
        aliases = list(getattr(self.cfg, "wake_aliases", []))
        query = extract_query_after_wake(text_lower, name, aliases)
        near = is_wake_word_detected(text_lower, name, list({*aliases, name}), float(
            getattr(self.cfg, "wake_fuzzy_ratio", 0.78))) or self.state_manager.was_speech_during_hot_window(onset, end)
        if not answer(self, query, onset, end, near=near, speaker_accepted=speaker_accepted):
            return False
        self.state_manager.clear_collection()
        self._transcript_buffer.mark_segment_processed(text_lower)
        return True

    def _handle_pending_confirmation(
        self, text_lower: str, utterance_start_time: float, utterance_end_time: float
    ) -> bool:
        """Answer a pending destructive-action confirmation from speech.

        Only a wake-word utterance or speech inside the hot window (which opens
        when Jarvis finishes asking) can answer; background speech neither
        authorises nor cancels. Returns True when the utterance was consumed.
        """
        from ..tools.confirmation import get_confirmation_store, VoiceResponseStatus
        store = get_confirmation_store()
        if not store.has_pending_voice() or autopilot.in_control() and store.autopilot_question() is not None:
            return False

        wake_word = getattr(self.cfg, "wake_word", "jarvis")
        aliases = list(getattr(self.cfg, "wake_aliases", []))
        fuzzy_ratio = float(getattr(self.cfg, "wake_fuzzy_ratio", 0.78))
        addressed = self._wake_timestamp is not None or is_wake_word_detected(
            text_lower, wake_word, list(set(aliases) | {wake_word}), fuzzy_ratio
        )
        in_hot_window = self.state_manager.was_speech_during_hot_window(
            utterance_start_time, utterance_end_time
        )
        if not (addressed or in_hot_window):
            debug_log("Pending confirmation ignored background speech (no wake word or hot window)", "safety")
            return False

        answer = extract_query_after_wake(text_lower, wake_word, aliases) if addressed else text_lower
        if not answer.strip():
            return False

        # The answer is read in the language Whisper detected for it, as the typed and queued paths do.
        detected_lang = self._last_detected_language or "en"
        voice_status = store.handle_voice_response(answer, language=detected_lang, started_at=utterance_start_time)
        if voice_status == VoiceResponseStatus.AFFIRMATIVE:
            debug_log("Voice confirmation approved by user", "safety")
            # The approved tool runs on a worker thread; the result arrives
            # through _deliver_confirmed_result. The listener returns at once.
            if not store.execute_pending_async(db=self.db, cfg=self.cfg):
                debug_log("Voice confirmation could not be claimed (expired or already taken)", "safety")
                self._deliver_confirmed_result("That confirmation is no longer valid.", False)
            return True
        if voice_status == VoiceResponseStatus.NEGATIVE:
            debug_log("Voice confirmation rejected by user", "safety")
            self._deliver_confirmed_result("Action cancelled.", False)
            return True
        if voice_status == VoiceResponseStatus.UNCLEAR:
            from .spoken_answers import ask_again
            ask_again(self, store.get_pending())
            return True
        # Unrelated speech continues. Control keeps its question until the planner
        # distinguishes a new instruction from a side question.
        debug_log(f"Voice confirmation {voice_status.value.lower()}", "safety")
        return False

    def _deliver_confirmed_result(self, reply: str, success: Optional[bool], private_sources=frozenset()) -> None:
        """Report a confirmed action's outcome through the normal output path.

        Runs on the confirmed-action worker thread (or the listener for
        cancellations); TTS and console output are queue-based and thread-safe.
        An outcome that quoted ``private_sources`` is spoken but withheld from the console.
        """
        from ..tools.confirmation import withheld_text
        icon = "⚠️" if success is None else ("✅" if success else "❌")
        print(f"  {icon} {withheld_text(reply, private_sources)}", flush=True)
        from ..autopilot.session import PRIVATE_SOURCE
        if PRIVATE_SOURCE in private_sources:
            self._speak_reply(reply, private_sources=private_sources)
        else:
            self._speak_reply(reply)

    def speak_announcement(self, text: str, private_sources=()) -> None:
        """Speak something Jarvis says on its own (a timer, alarm or reminder) through the normal reply
        output, so a stop or barge-in cuts it like any reply and the hot window opens after it.
        While the user is mid-request or a reply is being generated it is only queued for speech, so it
        never ends that engagement or changes the face. Thread-safe: TTS output is queue-based."""
        options = {"private_sources": private_sources} if private_sources else {}
        if self._is_engaged() or self._unspoken_replies():
            if self.tts is not None and self.tts.enabled:
                debug_log("announcement queued behind the request in progress", "voice")
                from ..autopilot.answers import playback
                flag = threading.Event()
                self._note_session_speech(flag, private_sources)
                finished = playback(text, private_sources)
                playing = None

                def started():
                    nonlocal playing
                    self.track_tts_start(text, **options)
                    playing = self.echo_detector.playback

                def end(played=True, begun=False):
                    # Another reply may be playing by now; only this speech ends its own tracking.
                    if playing is not None and self.echo_detector.playback is playing:
                        self.echo_detector.track_tts_finish()
                    if finished:
                        finished(played, begun)

                callbacks = {"first_audio_callback": started, "completion_callback": end}
                if getattr(self.tts, "reports_playback_failure", False) is True:
                    callbacks["failure_callback"] = lambda begun=False: end(False, begun)
                self.tts.speak(text, cancel=flag, **callbacks)
            else:
                self._show_silent_question(text, private_sources)
            return
        self._speak_reply(text, **options)

    def _note_session_speech(self, flag: threading.Event, private_sources) -> None:
        if autopilot.PRIVATE_SOURCE in private_sources:
            with self._reply_lock:
                self._session_speech.add(flag)

    def silence_session(self) -> None:
        """Autopilot has ended: cut off what it is saying or has queued, and open no follow-up window for it.
        Other speech, such as a reminder, goes on."""
        with self._reply_lock:
            flags = set(self._session_speech)
            latest = self._latest_spoken_reply
            if (owner := getattr(latest, "capture_owner", None)) is not None and owner.session:
                flags.add(latest)
            self._session_speech.clear()
            for flag in flags:
                flag.set()
                if cancel := getattr(self.tts, "cancel_request", None):
                    cancel(flag)
            opened = [entry for entry in self._voice_replies if entry[0] in flags]
            self._voice_replies = tuple(entry for entry in self._voice_replies if entry not in opened)
            if latest in flags:
                self._latest_spoken_reply = None
            playback = self.echo_detector.playback
            if flags and playback and not playback.finish:
                self.echo_detector.track_tts_finish()  # the echo tail after the cut is still Jarvis
        for _flag, reply in opened:
            reply.interrupt()
        self.state_manager.cancel_hot_window_activation()
        self.state_manager.close_hot_window()
        if (self._latest_spoken_reply is None and not self._pending_replies and not self._is_engaged()
                and not self.state_manager.is_collecting()):
            set_state(AssistantState.IDLE)
        debug_log(f"the session's speech was silenced ({len(flags)})", "voice")

    def _prepare_reply(self, text: str, names: list[str]) -> None:
        """Start one opted-in cloud request on the normal serial reply worker."""
        from ..daemon import is_query_running
        mode = reply_modes.active_mode()
        if mode not in reply_modes.CLOUD_MODES or self._early_reply is not None or is_query_running():
            return
        # Require a literal leading name and preserve the request's case and punctuation.
        query = _leading_request(text, names)
        if not query:
            return
        if mode == reply_modes.API:
            # A loopback API can be the same serial server used by the judge.
            from urllib.parse import urlsplit
            server = (self.cfg.ollama_base_url if self.cfg.llm_provider == "ollama" else self.cfg.llm_base_url)
            try:
                api, judge = urlsplit(self.cfg.api_base_url), urlsplit(server)
                loopback = {"localhost", "127.0.0.1", "::1"}
                shared_host = api.hostname == judge.hostname or {api.hostname, judge.hostname} <= loopback
                api_port = api.port or (443 if api.scheme == 'https' else 80)
                judge_port = judge.port or (443 if judge.scheme == 'https' else 80)
                if shared_host and api_port == judge_port:
                    return
            except ValueError:
                return
        signal = EarlyReply(mode)
        self._early_reply = query, signal
        self._submit_reply(query, signal, True)
        debug_log("voice reply preparation started", "voice")

    def _cancel_early(self) -> None:
        with self._reply_lock:
            if self._early_reply is not None:
                _, signal = self._early_reply
                self._early_reply = None
                signal.set()
                debug_log("voice reply preparation discarded", "voice")

    def _submit_reply(self, query: str, cancelled: threading.Event, addressed: bool, may_confirm: bool = True,
                      own_words: bool = True) -> None:
        if getattr(self.cfg, "autopilot_enabled", False) is True:
            cancelled.capture_owner = self._capture_owner
        if self._reply_executor is None:
            self._reply_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-reply")
        selection_request = None
        if sys.platform == "win32" and getattr(self.cfg, "windows_tools_enabled", False) is True:
            from ..tools.confirmation import get_dialog_callback
            if get_dialog_callback() is not None:
                from ..platform.windows.selection import pin_for_voice
                if isinstance(cancelled, EarlyReply):
                    # The bridge may prepare a reply, but the target belongs to the final dispatch.
                    selection_request = cancelled.selection_request = Future()
                else:
                    selection_request = pin_for_voice(cancelled)
        self._reply_executor.submit(self._generate_reply, query, self._last_detected_language, self._turn,
                                    cancelled, addressed, may_confirm, own_words, selection_request,
                                    addressed or self._request_may_control)

    def _watch_reply(self, flag: threading.Event, *, turn=None, progress=None) -> None:
        if self._waits is None:
            return
        now = time.monotonic()
        turn = turn or self._turn
        age = max(0., turn.elapsed_ms() / 1000) if turn is not None else 0.
        mode = reply_modes.active_mode()
        limit = REPLY_LIMIT
        if mode in reply_modes.CLOUD_MODES:
            limit = float(getattr(self.cfg, f"{mode}_timeout_sec", REPLY_LIMIT)) + 2.
        flag.progress = progress or getattr(flag, "progress", None) or Progress()
        wait = self._waits[flag] = _ReplyWait(now - age, now + limit, progress=flag.progress)
        if isinstance(flag, EarlyReply):
            wait.stage = DesktopEvent(f"waiting_{mode}")

    def _stop_waiting(self, flag: threading.Event) -> None:
        with self._reply_lock:
            if self._waits:
                wait = self._waits.pop(flag, None)
                if wait:
                    wait.progress.stop()

    def _report_wait(self) -> None:
        """Poll from the capture loop. No timer survives the request it describes."""
        if not self._waits:
            if (not self._waiting_shown and self._turn and self._is_engaged()
                    and self._turn.elapsed_ms() >= 2500):
                if self._judging is not None:
                    event = DesktopEvent.WAITING_INTENT
                elif self.state_manager.is_collecting() and self._speech_pending():
                    event = DesktopEvent.WAITING_SPEECH
                else:
                    return
                self._waiting_shown = True
                print(f"  ⏳ {VOICE_MESSAGES[event]}", flush=True)
                emit_desktop_event(event)
            return
        with self._reply_lock:
            if self._should_stop or not self._waits:
                return
            flag, wait = next(iter(self._waits.items()))
            if flag.is_set():
                self._stop_waiting(flag)
                return
            now = time.monotonic()
            if now >= wait.deadline:
                from ..reply.cancellation import stop_request
                self._stop_waiting(flag)
                stop_request(flag)
                debug_log(f"voice deadline reached at {wait.stage.value}", "voice")
                if wait.stage == DesktopEvent.WAITING_VOICE:
                    cancel = getattr(self.tts, "cancel_request", None)
                    if cancel:
                        cancel(flag)
                    self._playback_failed(flag)
                    return
                print(f"  ⚠️  {VOICE_MESSAGES[DesktopEvent.REPLY_TIMEOUT]}", flush=True)
                emit_desktop_event(DesktopEvent.REPLY_TIMEOUT)
                if not self._waits:
                    self._speak_reply(VOICE_MESSAGES[DesktopEvent.REPLY_TIMEOUT])
                return
            elapsed = now - wait.started
            if elapsed >= 2.5 and not wait.shown:
                wait.shown = True
                debug_log(f"voice waiting: {wait.stage.value}", "voice")
                print(f"  ⏳ {VOICE_MESSAGES[wait.stage]}", flush=True)
                emit_desktop_event(wait.stage)
            if elapsed >= 7 and wait.stage != DesktopEvent.WAITING_VOICE:
                self.speak_progress(VOICE_MESSAGES[wait.stage], wait.progress)

    def speak_progress(self, text, progress: Progress):
        """Offer one quiet, cancellable line. No history, engagement or follow-up window."""
        with self._reply_lock:
            if (self._should_stop or self._progress or self.is_speech_active or self._latest_spoken_reply
                    or self._capture_backlog_pending() or not self.tts or self.tts.ready is not True
                    or self.tts.is_speaking()):
                return

            def finished():
                if self._progress is progress:
                    self._progress = None
                    if playback is not None and self.echo_detector.playback is playback:
                        self.echo_detector.track_tts_finish()
                        if not self._should_stop and self._waits:
                            set_state(AssistantState.THINKING)

            def retire():
                cancel = getattr(self.tts, "cancel_request", None)
                if cancel:
                    cancel(progress.cancelled)
                finished()

            def started():
                nonlocal playback
                with self._reply_lock:
                    if self._progress is progress:
                        self.track_tts_start(text)
                        playback = self.echo_detector.playback

            playback = None
            if not progress.claim(retire):
                return
            self._progress = progress
            if progress.cancelled.is_set():
                finished()
                return
            self.tts.speak(text, cancel=progress.cancelled, first_audio_callback=started, completion_callback=finished)

    def _dispatch_query(self, query: str) -> None:
        """
        Hand a complete query to the serial reply worker.

        Returns at once, so the listener keeps capturing and transcribing
        while the reply is generated and an engaged stop can cancel it.

        Args:
            query: Complete user query to process
        """
        # Submit under the same lock as shutdown so a late transcript cannot restart the worker.
        with self._reply_lock:
            if self._should_stop:
                return
            debug_log("dispatching voice query", "voice")
            self._mark_turn("dispatch")
            self._last_model_use = time.monotonic()
            set_state(AssistantState.THINKING)
            if self._early_reply is not None:
                candidate, signal = self._early_reply
                if candidate == query and signal.mode == reply_modes.active_mode() and not signal.is_set():
                    self._early_reply = None
                    self._pending_replies += (signal,)
                    if signal.selection_request is not None:
                        from ..platform.windows.selection import pin_for_voice
                        pin_for_voice(signal, signal.selection_request)
                    self._watch_reply(signal)
                    signal.approved.set()
                    debug_log("prepared voice reply approved", "voice")
                    return
                self._cancel_early()
            cancelled = threading.Event()
            self._pending_replies += (cancelled,)
            self._watch_reply(cancelled)
            self._submit_reply(query, cancelled, self._request_addressed, not self._request_session_only,
                               self._request_own_words)

    def _reply_to_aside(self, query, language, turn, addressed, progress=None):
        """An authorised side question classified by Autopilot needs just the ordinary reply."""
        with self._reply_lock:
            if self._should_stop or self._dictation_active:
                return
            if self._reply_executor is None:
                self._reply_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-reply")
            flag = threading.Event()
            flag.capture_owner = self._capture_owner
            self._pending_replies += (flag,)
            self._watch_reply(flag, turn=turn, progress=progress)
            self._reply_executor.submit(self._generate_reply, query, language, turn, flag, addressed, aside=True)

    def _generate_reply(self, query: str, language: Optional[str], turn: Optional[TurnLatency],
                        cancelled: threading.Event, addressed: bool = True, may_confirm: bool = True,
                        own_words: bool = True, selection_request=None, may_control: bool = True, *, aside=False) -> None:
        """Run the reply engine for one query on the reply worker and speak it."""
        voice = None
        if getattr(self.tts, "speaks_sentences", None) is True and self.tts.enabled:
            voice = VoiceReply(_ReplySpeech(self, turn, cancelled),
                               on_first_text=None if turn is None else lambda: turn.mark("first text"))
            with self._reply_lock:
                self._voice_replies += ((cancelled, voice),)
        try:
            if cancelled.is_set():
                return
            from ..reply.cancellation import cancel_scope, wait_for_approval
            from ..reply.engine import run_reply_engine
            from ..daemon import query_lock

            # The shared voice+text query lock keeps voice and text chat from
            # running the engine concurrently against the same dialogue memory.
            # Voice waits for a text query rather than being dropped.
            try:
                with query_lock(), cancel_scope(cancelled):
                    if getattr(cancelled, "capture_owner", self._capture_owner) is not self._current_owner():
                        cancelled.set()
                        self._stop_waiting(cancelled)
                        return
                    if cancelled.is_set():
                        return
                    if self._waits and (wait := self._waits.get(cancelled)):
                        wait.stage = DesktopEvent(f"waiting_{reply_modes.active_mode()}")
                    engine_started = time.perf_counter()
                    reply = run_reply_engine(
                        self.db, self.cfg, None, query, self.dialogue_memory,
                        language=language, addressed=addressed, may_confirm=may_confirm,
                        own_words=own_words, voice=voice, may_control=may_control,
                        selection_request=selection_request, **({"autopilot_aside": True} if aside else {}),
                    )
                    wait_for_approval()  # A provider can finish without a deliverable reply.
                    if turn is not None:
                        turn.mark("reply engine", (time.perf_counter() - engine_started) * 1000)
            except Exception as e:
                if cancelled.is_set():
                    return
                if isinstance(cancelled, EarlyReply):
                    while not cancelled.approved.wait(.02):
                        if cancelled.is_set():
                            return
                # A failed request reports the error only after dispatch.
                print(f"\n  ❌ Reply engine error: {type(e).__name__}", flush=True)
                debug_log(f"reply engine exception: {type(e).__name__}", "voice")
                if voice is not None:
                    voice.close()
                # Spoken like any reply, so echo timing, the face and the hot window follow it
                self._speak_reply("Sorry, I encountered an error processing your request.",
                                  reply_flag=cancelled)
                return

            if cancelled.is_set():
                debug_log("reply discarded: stopped while it was being generated", "voice")
                return
            if voice is not None and voice.owns_reply and reply:
                if not voice.opened:
                    voice.speak(reply, whole=not getattr(self.cfg, "speak_replies_early", True))
            else:
                self._speak_reply(reply, turn, reply_flag=cancelled)
        finally:
            if voice is not None:
                voice.close()  # an utterance left open would hold up every later one
                if cancelled.is_set():
                    voice.interrupt()
            with self._reply_lock:
                if voice is not None and (cancelled.is_set() or not voice.opened):
                    self._voice_replies = tuple(e for e in self._voice_replies if e[0] is not cancelled)
                if self._begun_reply is cancelled:
                    self._begun_reply = None
                self._pending_replies = tuple(
                    flag for flag in self._pending_replies if flag is not cancelled)

    def _begin_collection(self, query: str, text_lower: str, addressed: Optional[bool] = None) -> None:
        """Accept an engaged utterance and collect the request it starts.

        The collection pause is measured from when the user stopped speaking,
        so Whisper and judge time count towards it. Speech the user has
        already started is kept so it can join the request; only audio
        captured while TTS is playing is discarded as likely echo.
        ``addressed`` defaults to whether this utterance carried the wake word.
        """
        if not query:
            self._warm_after_idle()
        self._request_addressed = self._wake_timestamp is not None if addressed is None else addressed
        self._request_may_control = self._request_addressed or self._speaker_accepted
        self._request_session_only = self._session_only and not self._request_addressed
        # What follows in the collection is added as heard, so only the query itself can be a model's wording.
        heard = extract_query_after_wake(text_lower, getattr(self.cfg, "wake_word", "jarvis"),
                                         list(getattr(self.cfg, "wake_aliases", [])))
        self._request_own_words = _words(query) in ([], _words(heard), _words(text_lower))
        self.state_manager.cancel_hot_window_activation()
        self._transcript_buffer.mark_segment_processed(text_lower)
        if self.tts is not None and self.tts.is_speaking():
            self._clear_audio_buffers()
        speech_end = self._turn.speech_end if self._turn is not None else None
        self.state_manager.start_collection(query, last_voice_time=speech_end)
        self._mark_turn("collection started")
        self._start_engagement()
        try:
            print(f"\n✨ Working on it: {self.state_manager.get_pending_query()}")
        except Exception:
            pass

    def _accept_hot_window_without_judge(self, text_lower: str, echo_reference: str) -> bool:
        """Take hot-window speech as a follow-up without the judge's verdict, unless it is pure echo.

        ``echo_reference`` is the reply the speech could echo ("" when it
        cannot hold Jarvis's own voice). Leading echo is stripped first, as on
        the other salvage paths, and only the rest is taken when it has at
        least ``min_salvage_words`` words. Returns whether the speech was taken.
        """
        if echo_reference:
            detector = self.echo_detector
            salvaged = detector.cleanup_leading_echo(text_lower)
            if salvaged == text_lower:
                salvaged = detector.salvage_after_echo_tail(text_lower) or text_lower
            if salvaged == text_lower:
                salvaged = detector.strip_echo_prefix(text_lower)
            if salvaged != text_lower and len(salvaged.split()) >= detector.min_salvage_words:
                debug_log("hot window fallback: leading echo stripped", "voice")
                self._transcript_buffer.update_last_segment_text(salvaged)
                text_lower = salvaged
            echo_score = fuzz.partial_ratio(text_lower, echo_reference.lower())
            tts_words = len(echo_reference.split())
            if echo_score >= 70 and len(text_lower.split()) <= max(tts_words * 1.3, tts_words + 3):
                debug_log(f"hot window fallback skipped: pure echo (score={echo_score})", "voice")
                return False
        print("  🧠 Intent fallback: accepting hot window speech", flush=True)
        debug_log("hot window fallback (judge unavailable)", "voice")
        self._begin_collection(text_lower, text_lower)
        return True

    def _speech_pending(self) -> bool:
        """True while the user is talking or an utterance awaits its transcript."""
        return (
            self._judging is not None
            or bool(self._held_transcripts)
            or self.is_speech_active
            or self._capture_backlog_pending()
            or self._transcription_jobs_q.unfinished_tasks > 0
            or not self._transcription_results_q.empty()
        )

    def _mark_turn(self, stage: str, duration_ms: Optional[float] = None) -> None:
        if self._turn is not None:
            self._turn.mark(stage, duration_ms)

    @staticmethod
    def _show_silent_question(text, private_sources):
        from ..autopilot.answers import playback
        if finished := playback(text, private_sources):
            finished(False)

    def _playback_failed(self, spoken: threading.Event, begun: bool = False) -> None:
        if finished := getattr(spoken, "_control_question", None):
            finished(False, begun)
        from ..tools.confirmation import get_confirmation_store
        get_confirmation_store().voice_question_finished(spoken, False)
        self._stop_waiting(spoken)
        self.activate_hot_window(spoken, played=False)
        print("  ⚠️  I couldn't play the reply. Check your speakers and voice settings.", flush=True)
        emit_desktop_event(DesktopEvent.SPEAKER_UNAVAILABLE)

    def _begin_speech(self, text: str, turn: Optional[TurnLatency], spoken: threading.Event,
                      private_sources=(), *, stream: Optional[_ReplySpeech] = None) -> Optional[dict]:
        """Prepare the listener for a reply that is about to be spoken, starting with ``text``.

        Returns the TTS callbacks that end it, or None when the reply was stopped first.
        """
        # End the engagement when TTS starts
        self._end_engagement()

        from ..tools.confirmation import get_confirmation_store

        from ..autopilot.answers import playback
        get_confirmation_store().voice_question_started(spoken, text)
        finished = playback(text, private_sources)
        if finished:
            spoken._control_question = finished

        def _on_tts_complete():
            debug_log("TTS completion callback triggered", "voice")
            if finished and not spoken.is_set():
                finished()
            get_confirmation_store().voice_question_finished(spoken, True)
            self._stop_waiting(spoken)
            self.activate_hot_window(spoken)

        def _on_tts_failure(begun=False):
            self._playback_failed(spoken, begun)

        def _on_duration_known(duration: float):
            # Exact timing for the echo detector
            debug_log(f"TTS exact duration: {duration:.2f}s", "voice")
            self.echo_detector._tts_exact_duration = duration

        def _on_first_audio():
            with self._reply_lock:
                if spoken.is_set():
                    return
                self.track_tts_start(text, private_sources)
                self._echo_reply = spoken
                if stream is not None:
                    utterance = stream._utterance
                    self.echo_detector.track_tts_timeline(lambda: utterance.timeline)
                    for sentence in stream._queued_sentences:
                        self.echo_detector.track_tts_sentence(sentence)
                    stream._queued_sentences.clear()
            self._stop_waiting(spoken)
            if turn is not None:
                turn.mark("first TTS audio")

        # TTS checks the same flag under its queue lock. Never hold the listener lock while
        # loading a voice, so Stop can interrupt the queued utterance during a slow load.
        with self._reply_lock:
            if spoken.is_set():
                return None
            self._latest_spoken_reply = spoken
            if self._waits and (wait := self._waits.get(spoken)):
                wait.progress.stop()
                wait.stage = DesktopEvent.WAITING_VOICE
                wait.deadline = time.monotonic() + 15
            debug_log(f"starting TTS for reply ({len(text)} chars)", "voice")
            if turn is not None:
                turn.mark("TTS requested")
        callbacks = dict(completion_callback=_on_tts_complete, duration_callback=_on_duration_known,
                         first_audio_callback=_on_first_audio)
        if getattr(self.tts, "reports_playback_failure", False) is True:
            callbacks["failure_callback"] = _on_tts_failure
        return callbacks

    def _open_reply_speech(self, sentence: str, turn: Optional[TurnLatency], flag: threading.Event,
                           stream: _ReplySpeech) -> Optional[Any]:
        """Open the utterance of a reply spoken sentence by sentence, or None when it was stopped first."""
        callbacks = self._begin_speech(sentence, turn, flag, stream=stream)
        if callbacks is None:
            return None
        with self._reply_lock:
            self._begun_reply = flag
        return self.tts.open_utterance(cancel=flag, **callbacks)

    def _silence(self) -> None:
        """Interrupt all speech. A reply cut short keeps only what was said in the conversation."""
        self.tts.interrupt()
        # One still being generated has said nothing yet and may be spoken later.
        opened = [entry for entry in self._voice_replies if entry[1].opened]
        self._voice_replies = tuple(entry for entry in self._voice_replies if entry not in opened)
        for _flag, reply in opened:
            reply.interrupt()

    def _speak_reply(self, reply: Optional[str], turn: Optional[TurnLatency] = None,
                     reply_flag: Optional[threading.Event] = None, private_sources=()) -> None:
        """Speak a reply and open the hot window when it finishes.

        ``reply_flag`` is the cancel flag of the reply worker job speaking it, so
        that job is not counted as a reply that follows this one.
        """
        spoken = reply_flag if reply_flag is not None else threading.Event()
        self._note_session_speech(spoken, private_sources)
        if reply and self.tts and self.tts.enabled:
            callbacks = self._begin_speech(reply, turn, spoken, private_sources)
            if callbacks is not None:
                self.tts.speak(reply, cancel=spoken, **callbacks)
        else:
            if reply and not spoken.is_set():
                self._show_silent_question(reply, private_sources)
            from ..tools.confirmation import get_confirmation_store
            get_confirmation_store().voice_question_finished(spoken, False)
            self._stop_waiting(spoken)
            debug_log(f"no TTS output: reply={bool(reply)}, tts={bool(self.tts)}, enabled={getattr(self.tts, 'enabled', False) if self.tts else False}", "voice")
            # Another reply still to come (generating, or queued and playing in
            # TTS) sets the face itself; a reply handed to TTS that is no longer
            # playing (stopped) does not count.
            follows = self._reply_that_follows(spoken)
            if follows == "queued" and not (self.tts is not None and self.tts.is_speaking()):
                follows = None
            if follows is not None:
                debug_log(f"no TTS output, but another reply follows ({follows}); face left as it is", "voice")
                return
            # End the engagement if there is no TTS response
            self._end_engagement()
            if not self.state_manager.is_collecting():
                set_state(AssistantState.IDLE)

    def _calculate_audio_energy(self, frames: list) -> float:
        """Calculate RMS energy from audio frames."""
        if not frames or np is None:
            return 0.0
        try:
            audio_data = np.concatenate(frames)
            rms = float(np.sqrt(np.mean(np.square(audio_data))))
            return rms
        except Exception:
            return 0.0

    def _current_owner(self):
        return autopilot.capture_owner() if getattr(self.cfg, "autopilot_enabled", False) is True else None

    def _sync_capture(self):
        owner = self._current_owner()
        if owner is not self._capture_owner:
            # New blocks can already be waiting after a transition. Only discard stale ones.
            self._clear_audio_buffers(drain=False)
            if self._capture_owner is not None and self._capture_owner.session:
                self._live_decoder = None
            self._capture_owner = owner
            self._recent_audio_energy.clear()
            self._barge_in_resume()
            self._barge_in_reset()
            if webrtcvad is not None and isinstance(self._vad, webrtcvad.Vad):
                self._vad = webrtcvad.Vad(int(getattr(self.cfg, "vad_aggressiveness", 2)))
            self._cancel_judge()
            self.state_manager.clear_collection()
            debug_log("microphone session changed, discarding earlier audio", "voice")
        return owner

    def _clear_audio_buffers(self, *, drain=True) -> None:
        """Clear all audio buffers and reset speech state.

        Call this on state transitions to prevent old audio from being
        incorrectly concatenated with new input.
        """
        if self._rolling is not None:
            self._rolling.voice.cancel.set()
            self._rolling = None
        self._utterance_frames = []
        self._stability = self._playback = None
        self._mixed_playback = False
        self._background_until = 0.0
        self._pre_roll.clear()
        self._pending_audio = None
        self.is_speech_active = False
        self._silence_frames = 0

        if (detector := self._silero) is not None:
            detector.reset()

        # Clear wake detection state
        self._wake_timestamp = None
        detector = self._wake_sound
        if detector is not None:
            detector.reset()

        # Drain the audio queue
        try:
            while drain and not self._audio_q.empty():
                self._audio_q.get_nowait()
        except Exception:
            pass

        debug_log("audio buffers cleared", "voice")

    def _is_speech_frame(self, frame, captured_at: Optional[float] = None) -> bool:
        """Determine if audio frame contains speech; ``captured_at`` (wall clock) times its published loudness."""
        if np is None:
            return True

        # Track energy for echo detection
        rms = float(np.sqrt(np.mean(np.square(frame))))
        self._recent_audio_energy.append(rms)
        voice_levels.publish(voice_levels.Voice.MICROPHONE, voice_levels.level_from_rms(rms), now=captured_at)

        if self._vad is None:
            return rms >= float(getattr(self.cfg, "voice_min_energy", 0.0045))

        # Keep WebRTC's history current even when Silero supplies the verdict.
        pcm16 = None
        try:
            vad_audio = _resample(frame.flatten(), getattr(self, "_stream_samplerate", self._samplerate), 16000)
            pcm16 = np.clip(vad_audio * 32768.0, -32768, 32767).astype(np.int16)
            fallback = bool(self._vad.is_speech(pcm16.tobytes(), 16000))
        except Exception as exc:
            if not self._vad_error_logged:
                self._vad_error_logged = True
                debug_log(f"VAD rejected audio frame: {exc}", "voice")
                print("  ⚠️  Speech detection failed; using audio-level detection. Enable voice_debug for details.", flush=True)
            fallback = rms >= float(getattr(self.cfg, "voice_min_energy", 0.0045))

        detector = self._silero
        if detector is not None and pcm16 is not None:
            try:
                verdict = detector.feed(pcm16)
                if verdict is not None:
                    return verdict
                if not detector.disabled:
                    return fallback
            except Exception as exc:
                debug_log(f"Silero frame failed ({type(exc).__name__})", "voice")
            self._silero = None
            detector.close(.01)
            print("  ⚠️  Silero unavailable. Using WebRTC.", flush=True)
        return fallback

    def _emit_low_confidence(self, event: LowConfidenceEvent) -> None:
        """Notify a consumer without allowing its failure to interrupt listening."""
        if self.on_low_confidence is None:
            return
        try:
            self.on_low_confidence(event)
        except Exception as exc:
            debug_log(f"low-confidence callback failed ({type(exc).__name__})", "voice")

    def _filter_noisy_segments(self, segments, *, private=False):
        """Filter out low-confidence Whisper segments."""
        min_confidence = getattr(self.cfg, "whisper_min_confidence", 0.3)
        marginal_threshold = min_confidence / 3  # Show user-visible log for marginal confidence
        # Threshold above which a segment is considered non-speech (hallucination during silence).
        # Checked independently of avg_logprob because Whisper can be confident about a
        # hallucinated phrase even when no real speech is present.
        no_speech_threshold = getattr(self.cfg, "whisper_no_speech_threshold", 0.5)
        filtered = []
        low_confidence_events = []

        private = private or getattr(self.cfg, "whisper_hints_enabled", False) is True
        for seg in segments:
            # Hard filter: high no_speech_prob means no real speech regardless of logprob.
            if hasattr(seg, 'no_speech_prob') and is_whisper_hallucination(seg.no_speech_prob, no_speech_threshold):
                debug_log(f"segment filtered (no_speech_prob={seg.no_speech_prob:.2f})", "voice")
                continue

            confidence = None
            if hasattr(seg, 'avg_logprob'):
                confidence = min(1.0, max(0.0, (seg.avg_logprob + 1.0)))
            elif hasattr(seg, 'no_speech_prob'):
                confidence = 1.0 - seg.no_speech_prob

            if confidence is not None and confidence < min_confidence:
                low_confidence_events.append(LowConfidenceEvent(
                    confidence, seg.text if not private and self.on_low_confidence is not None else ""))
                if confidence >= marginal_threshold and not private:
                    # Marginal confidence - show in log viewer (not debug)
                    print(f'🔇 Low confidence ({confidence:.2f}): "{seg.text.strip()[:50]}..."', flush=True)
                else:
                    debug_log(f"segment filtered (confidence={confidence:.2f})", "voice")
                continue

            filtered.append(seg)

        return filtered, tuple(low_confidence_events)

    def _is_repetitive_hallucination(self, text: str) -> bool:
        """
        Detect repetitive hallucinations that Whisper produces on quiet/ambiguous audio.

        Common patterns include repeated single words like "don't don't don't..."
        or repeated short phrases. Also detects character-level repetition patterns
        like "Jろ Jろ Jろ..." which may appear with or without spaces.

        Args:
            text: Transcribed text to check

        Returns:
            True if the text appears to be a hallucination
        """
        import re
        from collections import Counter

        if not text:
            return False

        text_stripped = text.strip()
        if len(text_stripped) < 6:
            return False

        # --- Character-level repetition detection ---
        # Remove all whitespace to detect patterns like "Jろ Jろ Jろ" or "JろJろJろ"
        text_no_space = re.sub(r'\s+', '', text_stripped.lower())

        # Look for repeating patterns of 1-5 characters appearing 3+ times consecutively
        # This catches "JろJろJろJろ" (pattern "Jろ" repeating)
        for pattern_len in range(1, 6):
            if len(text_no_space) < pattern_len * 3:
                continue

            # Check if text is mostly composed of a repeating pattern
            for start in range(pattern_len):
                pattern = text_no_space[start:start + pattern_len]
                if not pattern:
                    continue

                # Count how many times this pattern repeats consecutively from this start position
                remaining = text_no_space[start:]
                repeat_count = 0
                pos = 0
                while pos + pattern_len <= len(remaining) and remaining[pos:pos + pattern_len] == pattern:
                    repeat_count += 1
                    pos += pattern_len

                # If pattern repeats 4+ times and covers most of the string, it's a hallucination
                covered_chars = repeat_count * pattern_len
                coverage = covered_chars / len(text_no_space) if text_no_space else 0

                if repeat_count >= 4 and coverage >= 0.6:
                    debug_log(f"character repetition: {repeat_count} times, coverage={coverage:.0%}", "voice")
                    return True

        # --- Word-level repetition detection (existing logic) ---
        words = text_stripped.lower().split()
        if len(words) < 4:
            return False

        # Strip punctuation from words for comparison (handles "word..." vs "word")
        clean_words = [re.sub(r'[^\w]', '', w) for w in words]
        clean_words = [w for w in clean_words if w]  # Remove empty strings

        if len(clean_words) < 4:
            return False

        word_counts = Counter(clean_words)
        most_common_word, most_common_count = word_counts.most_common(1)[0]

        # If a single word makes up more than 50% of all words and appears 4+ times
        if most_common_count >= 4 and most_common_count / len(clean_words) > 0.5:
            debug_log(f"word repeated {most_common_count} times", "voice")
            return True

        # Check for repeated consecutive sequences (e.g., "don don don" or "stop stop stop")
        # Look for any word repeated 3+ times consecutively
        consecutive_count = 1
        for i in range(1, len(clean_words)):
            if clean_words[i] == clean_words[i-1]:
                consecutive_count += 1
                if consecutive_count >= 3:
                    debug_log(f"consecutive repetition {consecutive_count}+ times", "voice")
                    return True
            else:
                consecutive_count = 1

        return False

    # Set from any thread (orb click); consumed on the listener thread.
    _manual_wake_toggle = False

    def toggle_manual_wake(self) -> None:
        """Stop a reply being generated or spoken; otherwise wake as if the wake word were
        spoken alone, or deactivate if already woken (thread-safe)."""
        with self._reply_lock:
            if ((self._early_reply is not None or (self._judging is not None and not self._reply_active()))
                    and (self.state_manager.is_collecting() or self.state_manager.is_hot_window_active())):
                self._cancel_judge()
                self._manual_wake_toggle = True
                return
        if self._stop_reply_in_progress():
            return
        debug_log("manual wake toggle requested", "voice")
        self._manual_wake_toggle = True

    # Set from any thread (a raised hand in gesture control); consumed on the listener thread.
    _listen_requested = False

    def listen_now(self) -> None:
        """Wait for a request as if the wake word were spoken alone. Unlike the orb's toggle it never ends a wait or
        a hot window already running and never interrupts a reply in progress (thread-safe)."""
        if self._judging is not None or self._reply_active():
            debug_log("listening request ignored: a reply is in progress", "voice")
            return
        debug_log("listening requested", "voice")
        self._listen_requested = True

    def _reply_active(self) -> bool:
        """Whether a reply is queued, being generated or spoken, or a bridge request or routine is running."""
        from ..bridge import runtime as bridge_runtime
        from ..routines import runner as routines
        speaking = self.tts is not None and self.tts.is_speaking()
        return bool(self._pending_replies or speaking or bridge_runtime.request_active() or routines.is_running())

    def _apply_listen_now(self) -> None:
        if self._dictation_active:
            return
        if self.state_manager.is_collecting() or self.state_manager.is_hot_window_active():
            debug_log("listening request: already listening", "voice")
            return
        debug_log("listening request: waiting for the request", "voice")
        self._turn = None
        self._begin_collection("", "", addressed=True)

    def _stop_reply_in_progress(self, *, collected: bool = False, pending: Optional[tuple] = None) -> bool:
        """Stop whatever reply is being generated or spoken at once. Returns whether there was one."""
        from ..bridge import runtime as bridge_runtime
        from ..daemon import query_handoff
        from ..reply.cancellation import stop_request
        from ..routines import runner as routines
        from ..tools.confirmation import get_confirmation_store
        with self._reply_lock, query_handoff:
            if pending is not None and any(flag not in pending for flag in self._pending_replies):
                # A dispatch raced with stop detection. Only the original jobs may be cancelled.
                for flag in pending:
                    stop_request(flag)
                return True
            if pending and not self._pending_replies and self._latest_spoken_reply not in pending:
                return True  # The original jobs finished before Stop. Leave any later work alone.
            speaking = self.tts is not None and (self.tts.is_speaking() or self._latest_spoken_reply is not None)
            bridge_active = bridge_runtime.request_active()
            routine_active = routines.is_running()
            judging = self._judging is not None and not self._judging.cancel.is_set()
            edit = get_confirmation_store().selection_stop_event()
            if not (judging or collected or self._pending_replies or speaking or bridge_active or routine_active or edit):
                return False
            self._cancel_judge()
            if edit is not None:
                stop_request(edit)
            for cancelled in self._pending_replies:
                stop_request(cancelled)
            if speaking:
                if self._latest_spoken_reply is not None:
                    stop_request(self._latest_spoken_reply)
                    self._latest_spoken_reply = None
                self._silence()
                self._barge_in_reset()  # interrupt() also restores a ducked volume
                self.echo_detector.track_tts_finish()  # the echo tail after the cut is still Jarvis
            if bridge_active:
                bridge_runtime.cancel_active_request("stop")
            if routine_active:
                routines.stop_running()
        debug_log("stopped the reply in progress", "voice")
        print("  🛑 Stopped", flush=True)
        self._end_engagement()
        self.state_manager.cancel_hot_window_activation()
        set_state(AssistantState.IDLE)
        return True

    def _stop_commands(self) -> list:
        from .stop import stop_commands
        return stop_commands(self.cfg)

    @staticmethod
    def _without_phrases(text: str, phrases: list) -> str:
        from .stop import without_phrases
        return without_phrases(text, phrases)

    def _is_bare_stop(self, text: str) -> bool:
        from .stop import is_bare_stop
        return is_bare_stop(text, self.cfg)

    def _is_spoken_stop(self, text_lower: str, utterance_start_time: float) -> bool:
        """True when speech captured during TTS is nothing but a stop phrase (and the wake word).

        Anything more ("stop the music", "please stop") is left to normal
        processing and the intent judge, so a command is never swallowed. A
        bare stop phrase without the wake word does not count while Jarvis is
        saying that very word, since it is then most likely its own echo.
        """
        wake_word = getattr(self.cfg, "wake_word", "jarvis")
        aliases = list(set(getattr(self.cfg, "wake_aliases", [])) | {wake_word})
        remainder = extract_query_after_wake(text_lower, wake_word, aliases)
        stop_commands = self._stop_commands()
        if not self._is_bare_stop(remainder):
            return False
        if is_wake_word_detected(text_lower, wake_word, aliases,
                                 float(getattr(self.cfg, "wake_fuzzy_ratio", 0.78))):
            return True
        heard_word_count = len(remainder.split())
        jarvis_was_saying = self.echo_detector.tts_words_near(
            self._tts_rate(), utterance_start_time, heard_word_count).lower()
        said_by_jarvis = [phrase for phrase in stop_commands
                          if self._without_phrases(remainder, [phrase]) != remainder
                          and self._without_phrases(jarvis_was_saying, [phrase]) != jarvis_was_saying]
        if said_by_jarvis:
            debug_log("bare stop phrase heard while Jarvis was saying it: treated as echo", "voice")
            return False
        return True

    def _stop_after_spoken_stop(self, captured_tts_start_time: float, spoken: Optional[threading.Event]) -> None:
        """Act on a stop heard during TTS, whether or not playback has ended since.

        Jarvis falls silent, replies queued behind this one are dropped and the
        follow-up window does not open (or closes if it already has). An Autopilot session ends.
        """
        from ..autopilot import session as _autopilot
        _autopilot.stop("stop phrase")
        with self._reply_lock:
            latest = self._latest_spoken_reply
            if (self.echo_detector._tts_start_time != captured_tts_start_time
                    or (latest is not None and latest is not spoken)):
                return  # A later reply started while the intent judge was working.
            if not self._stop_reply_in_progress():
                print("  🛑 Stopped", flush=True)
                self.state_manager.cancel_hot_window_activation()
                set_state(AssistantState.IDLE)
            self.state_manager.close_hot_window()

    def _apply_manual_wake_toggle(self) -> None:
        """Wake if idle; drop back to idle if waiting for a request or in the hot window."""
        if self._dictation_active:
            return
        if self.state_manager.is_collecting():
            debug_log("manual wake: deactivating, discarding the pending request", "voice")
            self.state_manager.clear_collection()
            self._end_engagement()
        elif self.state_manager.is_hot_window_active():
            debug_log("manual wake: deactivating, ending the hot window", "voice")
            self.state_manager.expire_hot_window(self.cfg.voice_debug)
            self._end_engagement()
        else:
            debug_log("manual wake: waiting for the request", "voice")
            # The click starts a new turn: the wait runs from now, not from
            # the end of whatever was last heard.
            self._turn = None
            self._begin_collection("", "", addressed=True)

    def _check_query_timeout(self) -> None:
        """Check if there's a pending query that has timed out, and check hot window expiry."""
        if self._early_reply is not None and self.is_speech_active:
            self._cancel_early()
        self._poll_judge()
        self._report_wait()
        if self._manual_wake_toggle:
            self._manual_wake_toggle = False
            self._apply_manual_wake_toggle()
        if self._listen_requested:
            self._listen_requested = False
            self._apply_listen_now()
        if self.state_manager.is_collecting():
            self.state_manager.note_voice_activity(self._last_voice_frame_time)
        if self.state_manager.check_collection_timeout(speech_pending=self._speech_pending()):
            query = self.state_manager.clear_collection()
            if query.strip():
                self._dispatch_query(query)
            else:
                # A wake (spoken or from the orb) that no request followed.
                debug_log("wake wait ended with no request; back to wake word mode", "voice")
                print("  💤 No request heard", flush=True)
                self._end_engagement()

        # Also check hot window expiry - this ensures the timeout is enforced
        # even when there's no audio being processed
        self.state_manager.check_hot_window_expiry(self.cfg.voice_debug)
        self._settle_wake_sound()

    def _start_voice_worker(self, target, name):
        """Own native work independently of the utterance or decoder which requested it."""
        with self._voice_workers_lock:
            if self._should_stop:
                return None
            self._voice_workers = {t for t in self._voice_workers if t.is_alive()}
            if any(t.name == name for t in self._voice_workers):
                # A detached rolling pass may still be inside native code. Retry on a later frame.
                return None
            worker = threading.Thread(target=target, name=name, daemon=True)
            try:
                worker.start()
            except RuntimeError:
                debug_log(f"{name} worker could not start", "voice")
                return None
            self._voice_workers.add(worker)
            return worker

    def _finish_voice_workers(self):
        if not hasattr(self, "_voice_workers_lock"):
            return
        deadline = time.monotonic() + .5
        with self._voice_workers_lock:
            workers, self._voice_workers = self._voice_workers, set()
            detector, self._silero = self._silero, None
        if detector is not None:
            detector.close(max(0., deadline - time.monotonic()))
        for worker in workers:
            worker.join(max(0., deadline - time.monotonic()))
            if worker.is_alive():
                debug_log(f"{worker.name} still finishing at shutdown", "voice")

    def _start_speech_detector(self) -> Optional[threading.Thread]:
        """Start optional model setup without delaying capture or waiting for a download."""
        mode = getattr(self.cfg, "speech_detector", "webrtc")
        if mode not in ("auto", "silero") or self._vad is None:
            return None

        def load():
            from ..utils.model_files import models_dir
            from .speech_detector import bundled_detector, load_silero

            if mode == "auto":
                detector = bundled_detector()
            else:
                print("  📥 Preparing Silero (first use may download 2.2 MB). Using WebRTC meanwhile.", flush=True)
                detector = load_silero(models_dir(), download=True)
            with self._voice_workers_lock:
                stopped = self._should_stop
                if not stopped:
                    self._silero = detector
            if stopped:
                if detector is not None:
                    detector.close()
                return
            if detector is None:
                reason = "Included Silero model missing, unverified or unable to load" if mode == "auto" else "Silero unavailable"
                print(f"  ⚠️  {reason}. Using WebRTC.", flush=True)
                emit_desktop_event(DesktopEvent.DETECTOR_FALLBACK)
            else:
                print("  ✅ Silero speech detection ready", flush=True)

        worker = self._start_voice_worker(load, "silero-load")
        if worker is None and not self._should_stop:
            print("  ⚠️  Silero unavailable. Using WebRTC.", flush=True)
            return None
        return worker

    def _load_wake_sound(self) -> None:
        """Load the wake word sound detector (may fetch its models once); runs off the listener thread."""
        from .wake_sound import create_wake_sound_detector

        detector = create_wake_sound_detector(self.cfg)
        if detector is not None and not self._should_stop:
            self._wake_sound = detector
            print("  👂 Wake word sound detection ready", flush=True)

    def _listen_for_wake_sound(self, frame, captured_at: float) -> None:
        """Feed one frame to the wake word sound detector; the face reacts while the user is still talking.

        The sound only gives early feedback. Whether Jarvis was addressed is
        still decided from the transcript, and ``_settle_wake_sound`` returns
        the face to idle when the transcript does not confirm it.
        """
        detector = self._wake_sound
        try:
            audio = _resample(frame.flatten(), getattr(self, "_stream_samplerate", self._samplerate), 16000)
            heard = detector.feed(np.clip(audio * 32768.0, -32768, 32767).astype(np.int16))
        except Exception as exc:
            self._wake_sound = None
            debug_log(f"wake sound detector failed: {type(exc).__name__}: {exc}", "voice")
            print("  ⚠️  Wake word sound detection stopped after an error; the wake word still works from the transcript.",
                  flush=True)
            return
        if not heard or self._dictation_active or self._is_engaged():
            return
        if replace_state(AssistantState.IDLE, AssistantState.LISTENING):
            self._wake_sound_at = captured_at
            debug_log("wake word heard by sound; waiting for the transcript to confirm it", "voice")

    def _settle_wake_sound(self, now: Optional[float] = None, transcribed_until: Optional[float] = None) -> None:
        """Return the face to idle when the speech after a wake word sound did not address Jarvis.

        A detection is settled once the transcript of the utterance it was
        heard in has been processed (``transcribed_until``, that utterance's
        end, reaches the detection), so speech carrying on around it never
        keeps the face lit. Without such a transcript it settles after a
        quiet second, or when even the longest utterance would have been
        transcribed by now (its audio was too short or dropped).
        """
        heard_at = self._wake_sound_at
        if heard_at is None:
            return
        now = time.time() if now is None else now
        if transcribed_until is None or transcribed_until < heard_at:
            quiet = not self._speech_pending() and now - heard_at >= self._WAKE_SOUND_SETTLE_SEC
            max_wait = int(getattr(self, "_normal_max_utt_frames", 0)) * getattr(self, "_frame_ms", 20) / 1000.0
            if not quiet and now - heard_at < max_wait + self._WAKE_SOUND_MAX_WAIT_MARGIN_SEC:
                return
        self._wake_sound_at = None
        if (self._is_engaged() or self.state_manager.is_collecting()
                or self.state_manager.is_hot_window_active()):
            return
        if replace_state(AssistantState.LISTENING, AssistantState.IDLE):
            debug_log("wake word sound not confirmed by the transcript; back to idle", "voice")

    def _reset_audio_health(self, now=None):
        now = time.monotonic() if now is None else now
        self._audio_started = now
        self._last_audio_callback = now
        self._last_health_check = now
        self._audio_peak = 0.0
        self._audio_frames_seen = 0
        self._speech_frames_seen = 0
        self._audio_dropped = 0
        self._callback_status = ''
        self._audio_callback_error = ''
        self._audio_health_warning = None

    _NO_CALLBACKS_WARNING = 'No microphone callbacks in the last 5 seconds'
    # Gaps between attempts to get a lost microphone back: doubling up to the cap.
    _CAPTURE_RETRY_FIRST_SECONDS = 5.0
    _CAPTURE_RETRY_MAX_SECONDS = 30.0
    _CAPTURE_RETRY_MAX_DOUBLINGS = math.ceil(math.log2(_CAPTURE_RETRY_MAX_SECONDS / _CAPTURE_RETRY_FIRST_SECONDS))
    _capture_stream = None
    _capture_device = None  # (name, host API) of the opened input, when one was selected
    _mic_probe_thread: Optional[threading.Thread] = None
    _capture_lost = False
    _capture_attempts = 0
    _capture_loss_reported = False  # The desktop shows the microphone as unavailable
    _capture_retry_at = 0.0
    _silence_reopened = False

    def _start_capture(self, stream_kwargs) -> int:
        """Open and start the capture stream on the selected input; returns its channel count."""
        with portaudio_lock:
            stream, rate, channels = open_input_stream(
                sd, self._samplerate, self._frame_ms, stream_kwargs, callback=self._on_audio,
            )
            stream_opened(stream, listener=True)
        try:
            with portaudio_lock:
                stream.start()
        except Exception:
            with portaudio_lock:
                try:
                    stream.close()
                    stream_closed(stream)
                except Exception:
                    pass
            raise
        self._capture_device = None
        if "device" in stream_kwargs:
            try:
                with portaudio_lock:
                    info = sd.query_devices(stream_kwargs["device"])
                self._capture_device = (info.get("name"), info.get("hostapi"))
            except Exception:
                pass
        self._capture_stream = stream
        self._stream_samplerate = rate
        self._frame_samples = max(1, int(rate * self._frame_ms / 1000))
        self._pending_audio = None
        return channels

    def _close_capture(self) -> None:
        stream, self._capture_stream = self._capture_stream, None
        if stream is None:
            return
        self._audio_peak = 0.0  # Only sound from the next stream counts as recovery
        with portaudio_lock:
            try:
                stream.abort()
            except Exception:
                pass
            try:
                stream.close()
                stream_closed(stream)
            except Exception:
                debug_log("microphone close failed, device refresh blocked", "voice")

    def _recover_capture(self, now=None) -> None:
        """Reopen the microphone after its stream stopped delivering audio.

        The first attempt reopens the same input. Later attempts first refresh
        the system's device list, which finds a microphone that was plugged
        back in and the current default input, and are spaced further apart
        up to a cap so a missing microphone keeps being looked for.
        """
        if self._dictation_active or self._should_stop:
            return
        if not self._capture_lost:
            if not self.is_speech_active and self._audio_q.empty() and (request := take_refresh_request(self._capture_stream)):
                self._close_capture()
                refreshed = self._refresh_audio_devices()
                try:
                    self._clear_audio_buffers(drain=False)
                    self._start_capture(self._capture_device_kwargs())
                    self._last_audio_callback = time.monotonic()
                except Exception as exc:
                    debug_log(f"microphone reopen failed ({type(exc).__name__})", "voice")
                    self._capture_lost = True
                finally:
                    request.set_result(refreshed)
            return
        now = time.monotonic() if now is None else now
        if now < self._capture_retry_at:
            return
        self._capture_lost = False
        self._capture_attempts += 1
        attempt = self._capture_attempts
        doublings = min(attempt - 1, self._CAPTURE_RETRY_MAX_DOUBLINGS)
        self._capture_retry_at = now + min(
            self._CAPTURE_RETRY_MAX_SECONDS, self._CAPTURE_RETRY_FIRST_SECONDS * 2 ** doublings)
        if attempt == 1:
            print("  🔄 Reconnecting to the microphone...", flush=True)
        self._close_capture()
        if attempt > 1:
            self._refresh_audio_devices()
        try:
            self._start_capture(self._capture_device_kwargs())
        except Exception as exc:
            debug_log(f"microphone reconnect attempt {attempt} failed: {exc}", "voice")
            self._capture_lost = True
            self._report_capture_loss()
            return
        self._clear_audio_buffers()
        self._last_audio_callback = now
        debug_log(f"microphone reopened (attempt {attempt}, {self._stream_samplerate} Hz)", "voice")

    def _report_capture_loss(self) -> None:
        """Tell the desktop once per outage. A muted microphone that still opens is not lost."""
        if not self._capture_loss_reported:
            self._capture_loss_reported = True
            emit_desktop_event(DesktopEvent.MICROPHONE_UNAVAILABLE)

    def _capture_device_kwargs(self) -> dict:
        """The input to reopen: as configured, with a device chosen by number found again by its name.

        Settings stores a chosen microphone as its device number, and a
        refreshed device list can give that number to another device.
        """
        selected = getattr(self.cfg, "voice_device", None)
        stream_kwargs = resolve_input_device(sd, selected)
        if self._capture_device is None or not str(selected).strip().isdigit():
            return stream_kwargs
        with portaudio_lock:
            devices = sd.query_devices()
        for index, device in enumerate(devices):
            if ((device.get("max_input_channels") or 0) > 0
                    and (device.get("name"), device.get("hostapi")) == self._capture_device):
                return {"device": index}
        raise ValueError("the selected microphone is not connected")

    def _refresh_audio_devices(self) -> bool:
        probe = self._mic_probe_thread
        if probe is not None and probe.is_alive():
            return False
        return refresh_audio_devices(sd)

    def _check_audio_health(self, now=None):
        """Report capture failures outside the real-time callback, without recording audio."""
        now = time.monotonic() if now is None else now
        if self._dictation_active:
            self._reset_audio_health(now)
            return
        if now - self._last_health_check < 5:
            return
        self._last_health_check = now
        warning = None
        if now - self._last_audio_callback >= 5:
            warning = self._NO_CALLBACKS_WARNING
        elif self._audio_peak <= 1e-7 and now - self._audio_started >= 10:
            warning = 'Microphone is delivering silent samples'
        if warning and warning != self._audio_health_warning:
            print(f"  ⚠️  {warning}. Check the selected input, mute and recording permissions.", flush=True)
            if sys.platform.startswith('linux'):
                print("     🎤 Check PipeWire/PulseAudio recording-source routing (pavucontrol or wpctl status); avoid monitor/output sources.", flush=True)
        elif not warning and self._audio_health_warning:
            print("  ✅ Microphone audio is arriving again.", flush=True)
        self._audio_health_warning = warning
        if warning is None and self._audio_peak > 1e-7 and not self._capture_lost:
            if self._capture_loss_reported and not self._should_stop:
                self._capture_loss_reported = False
                emit_desktop_event(DesktopEvent.LISTENER_READY)
            self._capture_attempts = 0
            self._capture_retry_at = 0.0
            self._silence_reopened = False
        elif warning == self._NO_CALLBACKS_WARNING:
            self._capture_lost = True
            self._report_capture_loss()
        elif warning and not self._silence_reopened:
            # Silence may be a stream that lost its device; a muted mic stays silent after one reopen.
            self._silence_reopened = True
            self._capture_lost = True
        if self._callback_status or self._audio_callback_error or self._audio_dropped:
            print(f"  ⚠️  Audio capture: {self._callback_status or self._audio_callback_error or 'queue full'}; {self._audio_dropped} blocks dropped.", flush=True)
            self._callback_status = self._audio_callback_error = ''
            self._audio_dropped = 0
        if self.cfg.voice_debug:
            debug_log(
                f"Audio capture: callbacks={self._callback_count}, frames={self._audio_frames_seen}, "
                f"speech_frames={self._speech_frames_seen}, peak={self._audio_peak:.6f}, "
                f"rate={self._stream_samplerate} Hz", "voice",
            )
        self._audio_peak = 0.0

    def _start_transcription_worker(self) -> None:
        if self._should_stop or self._transcription_worker_thread is not None:
            return
        self._transcription_worker_thread = threading.Thread(
            target=self._run_transcription_worker,
            daemon=True,
            name="jarvis-whisper-transcription",
        )
        self._transcription_worker_thread.start()
        debug_log("started serial Whisper transcription worker", "voice")

    def _transcription_is_current(self, generation: int) -> bool:
        return (
            not self._should_stop
            and not self._dictation_active
            and generation == self._dictation_generation
        )

    def _run_transcription_worker(self) -> None:
        while True:
            job = self._transcription_jobs_q.get()
            if job is None:
                return
            try:
                self._transcribe_job(job)
            except Exception as exc:
                # One bad job costs that utterance, never the worker: later speech is still transcribed.
                debug_log(f"transcription job failed ({type(exc).__name__}); worker continues", "voice")
                if (live := getattr(job, "live", None)) is not None:
                    live.close()
            finally:
                # A job stays pending until its result is queued for the listener.
                self._transcription_jobs_q.task_done()

    def _transcribe_job(self, job: _TranscriptionJob) -> None:
        if not self._transcription_is_current(job.dictation_generation):
            return
        transcribe_started = time.time()
        try:
            if getattr(job, "owner", None) is not self._current_owner():
                return
            playback = getattr(job, "playback", None)
            if getattr(job, "live", None) is not None:
                text, language, low_confidence_events = self._transcribe_audio(job.audio, private=True, live=True)
            elif playback and playback.private:
                text, language, low_confidence_events = self._transcribe_audio(job.audio, private=True)
            else:
                text, language, low_confidence_events = self._transcribe_audio(job.audio)
        except Exception as exc:
            debug_log(f"transcription worker error: {type(exc).__name__}", "voice")
            text, language, low_confidence_events = "", None, ()
        speaker_verdict = self._verify_speaker(job)
        TurnLatency(job.speech_end_time).mark(
            f"Whisper (queued {(transcribe_started - job.end_time) * 1000:.0f} ms, "
            f"{self._whisper_device or self._whisper_backend}/{self._whisper_compute or 'default'})",
            (time.time() - transcribe_started) * 1000,
        )
        if not self._transcription_is_current(job.dictation_generation):
            return
        self._transcription_results_q.put(
            _TranscriptionResult(
                text=text,
                language=language,
                low_confidence_events=low_confidence_events,
                start_time=job.start_time,
                end_time=job.end_time,
                speech_end_time=job.speech_end_time,
                energy=job.energy,
                dictation_generation=job.dictation_generation,
                captured_during_tts=job.captured_during_tts,
                captured_tts_start_time=job.captured_tts_start_time,
                speaker_verdict=speaker_verdict,
                live=getattr(job, "live", None),
                probe=getattr(job, "probe", False),
                owner=getattr(job, "owner", None),
                playback=getattr(job, "playback", None),
                voice_onset_time=getattr(job, "voice_onset_time", 0.0) or 0.0,
            )
        )

    def _verify_speaker(self, job: _TranscriptionJob) -> Verdict:
        """Judge whether a captured utterance is the owner's voice, on the worker thread.

        Speech captured while TTS plays is never judged here: Jarvis's own voice
        is in it, and echo handling and barge-in own that case.
        """
        verifier = self._speaker_verifier
        if verifier is None or job.captured_during_tts:
            return Verdict.UNKNOWN
        try:
            verdict = verifier.check(job.audio)
        except Exception as exc:
            # Verification never blocks speech, and an error here must not end the Whisper worker.
            debug_log(f"speaker check failed ({type(exc).__name__}); not blocking speech", "voice")
            return Verdict.UNKNOWN
        score = getattr(verifier, "last_score", None)
        debug_log(f"speaker check: {verdict.value}"
                  + (f" (score {score:.2f})" if score is not None else ""), "voice")
        return verdict

    def _finish_transcription_worker(self) -> None:
        worker = self._transcription_worker_thread
        if worker is None:
            return
        self._should_stop = True
        while True:
            try:
                self._transcription_jobs_q.get_nowait()
            except queue.Empty:
                break
        self._transcription_jobs_q.put_nowait(None)
        worker.join(timeout=0.5)
        self._transcription_worker_thread = None
        while True:
            try:
                self._transcription_results_q.get_nowait()
            except queue.Empty:
                break
        if worker.is_alive():
            debug_log("Whisper transcription still finishing after listener shutdown", "voice")
        else:
            debug_log("finished queued Whisper transcription work", "voice")

    def _cancel_judge(self) -> None:
        with self._reply_lock:
            self._cancel_early()
            if self._judging is not None:
                self._judging.cancel.set()
                self._held_transcripts = ()
                debug_log("intent judgement cancelled", "voice")

    def _finish_judge(self) -> None:
        with self._reply_lock:
            self._cancel_judge()
            self._judging = None
            self._judge_pending = None

    def _poll_judge(self) -> None:
        """Resume the oldest transcript, then replay later speech in capture order."""
        job = self._judging
        if job is None:
            return
        expired = not job.future.done()
        if expired and not job.cancel.is_set() and time.perf_counter() < job.deadline:
            return
        with self._reply_lock:
            if self._judging is not job:
                return
            self._judging = None
            try:
                if not job.cancel.is_set() and not self._should_stop:
                    self._mark_turn("intent judge", (time.perf_counter() - job.started) * 1000)
                    if expired:
                        job.cancel.set()
                        debug_log("intent budget exhausted, using addressed speech", "voice")
                        job.decide(None, expired=True)
                    else:
                        job.decide(job.future.result())
                else:
                    self._end_own_engagement(job.engaged_here)
            except Exception as exc:
                self._transcript_failed(exc)
            finally:
                self._resolve_barge_in()
        while self._held_transcripts and self._judging is None:
            result, self._held_transcripts = self._held_transcripts[0], self._held_transcripts[1:]
            self._handle_transcription_result(result, replay=True)

    def _stop_while_judging(self, result: _TranscriptionResult) -> bool:
        """Only a verified, addressed Stop or a genuine TTS interruption can overtake speech."""
        if getattr(result, "speaker_verdict", None) is Verdict.OTHER:
            return False
        text = result.text.strip().lower()
        name = self.cfg.wake_word
        aliases = self.cfg.wake_aliases
        if not self._is_bare_stop(extract_query_after_wake(text, name, aliases)):
            return False
        if result.captured_during_tts:
            if (self.echo_detector._tts_start_time != result.captured_tts_start_time
                    or not self._is_spoken_stop(text, result.start_time)):
                return False
            self._stop_after_spoken_stop(result.captured_tts_start_time, self._latest_spoken_reply)
        elif (is_wake_word_detected(text, name, aliases, self.cfg.wake_fuzzy_ratio)
              or self.state_manager.was_speech_during_hot_window(result.start_time, result.end_time)):
            self._stop_reply_in_progress()
        else:
            return False
        if self.state_manager.is_collecting():
            self.state_manager.clear_collection()
        self.state_manager.close_hot_window()
        return True

    def _transcript_failed(self, exc: Exception) -> None:
        self._cancel_early()
        debug_log(f"transcript processing failed ({type(exc).__name__}), still listening", "voice")
        print("  ⚠️  Could not process that utterance, still listening.", flush=True)
        if not self.state_manager.is_collecting():
            self._end_engagement()

    def _handle_transcription_result(self, result: _TranscriptionResult, *, replay: bool = False) -> None:
        """Process one transcript; a failure costs that utterance, never the listener loop."""
        try:
            if not self._transcription_is_current(result.dictation_generation):
                return
            if getattr(result, "owner", None) is not self._current_owner():
                return
            playback = getattr(result, "playback", None)
            if playback and result.captured_during_tts:
                # A later reply cannot vouch for this recording. Check the captured words
                # before logging, buffering or allowing Control to see a possible echo.
                current = self.echo_detector.playback
                changed = not current or current.start != playback.start or current.text != playback.text
                if changed or playback.private and not result.live:
                    if not playback.text or fuzz.partial_ratio(result.text.lower(), playback.text) >= 70:
                        debug_log("captured playback echo discarded", "voice")
                        return
            if getattr(result, "live", None) is not None:
                if not result.live.is_set():
                    self._apply_transcription_result(result)
                return
            if not replay and getattr(result, "probe", False) and not self._stable_endpoint(result):
                return
            if not replay and result.text and result.text.strip():
                separator = "" if self._first_utterance else f"\n{'─' * 50}"
                self._first_utterance = False
                print(f'{separator}\n📝 Heard: "{result.text}"', flush=True)
            if self._early_reply is not None and result.text:
                self._cancel_early()
            if self._judging is not None:
                if self._stop_while_judging(result):
                    return
                if len(self._held_transcripts) >= self._MAX_HELD_TRANSCRIPTS:
                    debug_log("intent backlog full, utterance discarded", "voice")
                    print("  ⚠️  Intent judge is behind, dropping this utterance.", flush=True)
                    return
                self._held_transcripts += (result,)
                return
            self._apply_transcription_result(result)
        except Exception as exc:
            self._transcript_failed(exc)
        finally:
            if getattr(result, "live", None) is not None:
                result.live.close()
            if self._judging is None:
                self._resolve_barge_in()

    def _barge_in_reset(self) -> None:
        """Forget barge-in progress; called when a reply starts or speech ends."""
        self._barge_in_fired = False
        self._barge_in_deadline = 0.0
        self._barge_in_voiced_frames = 0
        self._barge_in_next_check = 0
        self._barge_in_passes = 0

    def _barge_in_settle(self) -> None:
        """Forget barge-in progress, restoring the volume first if a barge-in had ducked TTS.

        The duck outlives the reply it was made for, so every path that drops the state while a
        barge-in is active must unduck, or later replies start at the ducked volume."""
        if self._barge_in_fired:
            self._barge_in_resume()
        self._barge_in_reset()

    def _barge_in_tick(self, is_voice: bool) -> None:
        """Duck TTS as soon as the owner's voice is heard over it, before Whisper runs.

        Jarvis's own voice is a different speaker, so voiced audio during
        playback that verifies as the owner for ``barge_in_verify_ms`` is the
        owner talking over it. The check slides: the most recent
        ``barge_in_verify_ms`` of audio is re-scored every 100 ms of voiced
        speech, so the owner joining a long stretch of Jarvis's own voice is
        found as soon as they have spoken for that long.
        """
        tts = self.tts
        if tts is None or not tts.is_speaking():
            if self._barge_in_fired or self._barge_in_voiced_frames:
                self._barge_in_settle()
            return
        now = time.time()
        if self._barge_in_fired:
            if now >= self._barge_in_deadline:
                debug_log("barge-in unresolved; restoring TTS volume", "voice")
                self._barge_in_resume()
            return
        verifier = self._speaker_verifier
        if (not is_voice or verifier is None
                or not bool(getattr(self.cfg, "barge_in_enabled", True))):
            return
        frame_ms = max(1, self._frame_ms)
        self._barge_in_voiced_frames += 1
        if self._barge_in_voiced_frames < self._barge_in_next_check:
            return
        window = max(1, int(int(getattr(self.cfg, "barge_in_verify_ms", 300)) / frame_ms))
        if self._barge_in_voiced_frames < window:
            return
        self._barge_in_next_check = self._barge_in_voiced_frames + max(1, 100 // frame_ms)
        try:
            audio = np.concatenate(self._utterance_frames[-window:], axis=0).flatten()
            stream_rate = getattr(self, "_stream_samplerate", self._samplerate)
            if stream_rate != 16000:
                audio = _resample(audio, stream_rate, 16000)
            score = verifier.score(audio, min_seconds=0.25)
        except Exception as exc:
            debug_log(f"barge-in check failed ({type(exc).__name__})", "voice")
            return
        if score is None or score < float(getattr(self.cfg, "speaker_barge_in_threshold", 0.2)):
            self._barge_in_passes = 0
            return
        self._barge_in_passes += 1
        if self._barge_in_passes < self._BARGE_IN_CONFIRMATIONS:
            return
        self._barge_in_fired = True
        self._barge_in_deadline = now + 6.0
        debug_log(f"barge-in: owner heard over TTS after {window * frame_ms} ms of speech", "voice")
        duck = getattr(tts, "duck", None)
        (duck if callable(duck) else tts.interrupt)()

    def _barge_in_resume(self) -> None:
        """Restore TTS volume after a barge-in that led nowhere."""
        tts = self.tts
        self._barge_in_fired = False
        self._barge_in_deadline = 0.0
        unduck = getattr(tts, "unduck", None)
        if tts is not None and callable(unduck):
            unduck()

    def _resolve_barge_in(self) -> None:
        """Let the transcript decide a ducked reply: a request or stop ends it, chatter resumes it."""
        if not self._barge_in_fired:
            return
        tts = self.tts
        if tts is None or not tts.is_speaking():
            self._barge_in_settle()
            return
        if self.state_manager.is_collecting() or self._unspoken_replies():
            debug_log("barge-in: request heard, stopping TTS", "voice")
            self._barge_in_reset()
            with self._reply_lock:
                if self._begun_reply is not None:
                    self._begun_reply.set()  # the model stops writing what will not be heard
                self._silence()
            self.echo_detector.track_tts_finish()  # an interrupted reply runs no completion callback
        else:
            debug_log("barge-in: no request heard, resuming TTS", "voice")
            self._barge_in_resume()

    def _apply_transcription_result(self, result: _TranscriptionResult) -> None:
        try:
            self._apply_transcript(result)
        finally:
            self._settle_wake_sound(transcribed_until=result.end_time)

    def _apply_transcript(self, result: _TranscriptionResult) -> None:
        if not self._transcription_is_current(result.dictation_generation):
            return
        for event in result.low_confidence_events:
            if not self._transcription_is_current(result.dictation_generation):
                return
            self._emit_low_confidence(event)
        if not self._transcription_is_current(result.dictation_generation):
            return
        self._last_detected_language = result.language
        self._waiting_shown = False
        self._turn = TurnLatency(result.speech_end_time)
        text = result.text
        live = getattr(result, "live", None)
        if live is not None:
            live.service._phase(live.session, live.session.phase, "")
        if not text or not text.strip():
            self.state_manager.check_hot_window_expiry(self.cfg.voice_debug)
            return

        if self._is_repetitive_hallucination(text):
            debug_log("rejected repetitive hallucination", "voice")
            self.state_manager.check_hot_window_expiry(self.cfg.voice_debug)
            return

        if live is None:
            self._transcript_buffer.add(
                text=text,
                start_time=result.start_time,
                end_time=result.end_time,
                energy=result.energy,
                is_during_tts=result.captured_during_tts,
            )
        self._process_transcript(
            text, result.energy, result.start_time, result.end_time,
            captured_during_tts=result.captured_during_tts,
            captured_tts_start_time=result.captured_tts_start_time,
            speaker_rejected=getattr(result, "speaker_verdict", None) is Verdict.OTHER,
            voice_onset_time=getattr(result, "voice_onset_time", 0.0) or 0.0,
            speaker_accepted=getattr(result, "speaker_verdict", None) is Verdict.OWNER,
            **({"live": live} if live is not None else {}),
        )

    def _show_echo(self, text: str) -> None:
        if self._private_speech:
            debug_log("private speech echo withheld", "voice")
            return
        preview = text[:50] + ("..." if len(text) > 50 else "")
        print(f'  🔇 Heard (echo): "{preview}"', flush=True)

    def _audio_frames(self, buf):
        """Keep native-rate frame boundaries across arbitrary callback block sizes."""
        mono = mono_capture(buf.samples if isinstance(buf, _Captured) else buf)
        if mono.size:
            self._audio_peak = max(self._audio_peak, float(np.max(np.abs(mono))))
        if self._pending_audio is not None:
            mono = np.concatenate((self._pending_audio, mono))
        count = len(mono) // self._frame_samples
        end = count * self._frame_samples
        self._pending_audio = mono[end:].copy()
        self._audio_frames_seen += count
        return [mono[start:start + self._frame_samples] for start in range(0, end, self._frame_samples)]

    def _on_audio(self, indata, frames, time_info, status):
        """Audio callback from sounddevice."""
        try:
            self._last_audio_callback = time.monotonic()
            self._callback_count += 1
            if status:
                self._callback_status = str(status)
            if self._should_stop or self._dictation_active:
                return
            owner = self._current_owner()
            detector = getattr(self, "echo_detector", None)
            playback = getattr(detector, "playback", None)
            if playback and playback.finish and time.time() >= playback.finish + detector.echo_tolerance:
                playback = None
            if owner is not getattr(self, "_queue_owner", None):
                # Only the capture callback publishes a new queue. A full old queue must
                # never crowd out the first words following Stop or a change of level.
                if not self._audio_q.empty():
                    self._audio_q = queue.Queue(maxsize=self._audio_q.maxsize)
                self._queue_owner = owner
            chunk = _Captured(indata.copy() if hasattr(indata, "copy") else indata, owner, playback)
            try:
                self._audio_q.put_nowait(chunk)
            except queue.Full:
                self._audio_dropped += 1
        except Exception as exc:
            self._audio_callback_error = str(exc)

    def _determine_whisper_backend(self) -> str:
        """Determine which Whisper backend to use based on config and availability."""
        backend_pref = getattr(self.cfg, "whisper_backend", "auto")

        if backend_pref == "mlx":
            if MLX_WHISPER_AVAILABLE:
                return "mlx"
            debug_log("MLX Whisper requested but not available, falling back to faster-whisper", "voice")
            return "faster-whisper"

        if backend_pref == "faster-whisper":
            return "faster-whisper"

        # Auto mode: prefer MLX on Apple Silicon
        if MLX_WHISPER_AVAILABLE and _is_apple_silicon():
            return "mlx"

        return "faster-whisper"

    def _apply_whisper_load_success(
        self, model_name: str, try_device: str, try_compute: str,
        device: str, compute: str, cpu_threads: int,
        context: str = "",
    ) -> str:
        """Record state and print diagnostics after a successful Whisper model load.

        Returns the resolved device string.
        """
        ct2_model = getattr(self.model, "model", None)
        resolved_device = str(getattr(ct2_model, "device", try_device)).lower()
        debug_log(
            f"faster-whisper initialised{context}: name={model_name}, "
            f"device={resolved_device}, compute={try_compute}, "
            f"cpu_threads={cpu_threads}",
            "voice",
        )
        self._whisper_device = resolved_device
        self._whisper_compute = try_compute

        if try_device != device and device in ("auto", "cuda"):
            print("     ⚠️  CUDA not available, using CPU (this may be slower)", flush=True)
            print("     💡 Tip: Install NVIDIA CUDA toolkit for faster speech recognition", flush=True)
        if try_compute != compute:
            print(f"     ⚠️  Using '{try_compute}' compute type ('{compute}' not supported)", flush=True)
        if resolved_device == "cpu":
            print(f"     ⚡ CPU mode: using {cpu_threads} threads with optimised decoding", flush=True)

        suffix = f" ({context})" if context else ""
        print(f"     🎤 Whisper '{model_name}' loaded on {resolved_device}{suffix}", flush=True)
        return resolved_device

    def _report_llm_warmup(self) -> None:
        """Describe model probes without claiming full role requests were tested."""
        results = self._llm_warmup_results
        groups = {}
        for key, label in (('chat', 'chat'), ('judge', 'intent judge'), ('router', 'tool router')):
            if key in results:
                groups.setdefault(results[key], []).append(label)
        for (name, ok), roles in groups.items():
            status = 'passed' if ok else 'failed'
            icon = '🔥' if ok else '⚠️'
            print(f"     {icon} Model '{name}': warmup probe {status} (used by {', '.join(roles)})", flush=True)
        if groups:
            print("     ℹ️ Warmup checks model loading, not full requests or their timeouts.", flush=True)
        if 'judge' in results:
            timeout = float(getattr(self.cfg, 'intent_judge_timeout_sec', 6.0))
            print(f"     🧠 Intent detection: {timeout:g}s timeout (full intent request not tested)", flush=True)
        if 'embed' in results:
            name, ok = results['embed']
            if ok:
                print(f"     📐 Embedding probe passed: '{name}'", flush=True)
            else:
                print(f"     ⚠️ Embedding probe failed: '{name}'. Check model availability and embedding settings.", flush=True)

    def _warm_after_idle(self) -> None:
        """A bare wake leaves time to reload the local chat model before the request."""
        now = time.monotonic()
        if (now - getattr(self, "_last_model_use", now) < 30 * 60 or _is_low_power_mode_enabled(self.cfg)
                or reply_modes.active_mode() != reply_modes.LOCAL or self.cfg.llm_provider != "ollama"
                or not self.cfg.llm_chat_model):
            return
        self._last_model_use = now
        debug_log("warming idle local chat model during wake wait", "voice")
        threading.Thread(target=warm_up_chat_model, daemon=True, name="wake-warmup",
                         args=(self.cfg, self.cfg.llm_chat_model, self.cfg.llm_routing_timeout_sec)).start()

    def _start_llm_warmup(self) -> list[threading.Thread]:
        """Pre-load chat and intent judge models via the active backend.

        Warmup goes through ``warm_up_chat_model`` → ``LLMBackend.warm_up``,
        so it pages models into Ollama's resident memory on the Ollama path
        and sends a minimal inference to load the model on an OpenAI-
        compatible server. Starts daemon threads concurrently so
        warmup overlaps with Whisper initialisation. When both models point
        at the same model, a single warmup covers both.

        Results land in ``self._llm_warmup_results`` keyed by role. The
        caller joins the returned threads with a shared deadline before
        reporting the probe outcomes and announcing "Listening!". Full
        role-specific requests and their deadlines are not exercised.
        """
        self._llm_warmup_results: dict[str, tuple[str, bool]] = {}

        if _is_low_power_mode_enabled(self.cfg):
            print("     🌱 Low power mode: LLM warmup skipped", flush=True)
            debug_log("low power mode enabled: skipping LLM warmup", "voice")
            return []

        chat_model = str(getattr(self.cfg, "llm_chat_model", "") or "").strip()
        # The chat model writes replies only in local reply mode, so a Codex or
        # Claude session never pre-loads it.
        reply_mode = reply_modes.active_mode()
        if chat_model and reply_mode != reply_modes.LOCAL:
            print(f"     ☁️ Chat model '{chat_model}' not pre-loaded ({reply_modes.LABELS[reply_mode]} replies)", flush=True)
            debug_log(f"reply mode {reply_mode}: skipping chat model warmup", "voice")
            chat_model = ""

        chat_timeout = float(getattr(self.cfg, "llm_routing_timeout_sec", 8.0))
        judge = self._intent_judge
        judge_model = judge.config.model if judge is not None else ""
        shared_judge = bool(chat_model) and judge_model == chat_model

        # Tool router — only warmed when the LLM selection strategy is active
        # AND it points at a model distinct from chat/judge. Routing runs on
        # the fast tier; resolving through the same tier helper the reply
        # engine uses keeps warmup targeting whatever the engine will actually
        # call. Skipping warmup for non-LLM strategies avoids loading a model
        # that won't be used this session.
        strategy = str(getattr(self.cfg, "tool_selection_strategy", "") or "").lower()
        from ..llm import resolve_model, Tier
        router_model_effective = resolve_model(self.cfg, Tier.FAST)
        router_model = router_model_effective if strategy == "llm" else ""
        shared_router = bool(router_model) and router_model in {chat_model, judge_model}

        embed_model = str(getattr(self.cfg, "embedding_model", "") or "").strip()

        threads: list[threading.Thread] = []

        if chat_model:
            def _warm_chat() -> None:
                ok = warm_up_chat_model(self.cfg, chat_model, timeout=chat_timeout)
                self._llm_warmup_results["chat"] = (chat_model, ok)
                # When chat and judge share a model, one warmup covers both.
                if shared_judge:
                    self._llm_warmup_results["judge"] = (chat_model, ok)
                # Router reusing chat_model is already covered.
                if router_model and router_model == chat_model:
                    self._llm_warmup_results["router"] = (chat_model, ok)

            threads.append(threading.Thread(target=_warm_chat, daemon=True, name="warmup-chat"))

        if judge is not None and not shared_judge:
            def _warm_judge() -> None:
                ok = judge.warm_up()
                self._llm_warmup_results["judge"] = (judge_model, ok)
                if router_model and router_model == judge_model:
                    self._llm_warmup_results["router"] = (judge_model, ok)

            threads.append(threading.Thread(target=_warm_judge, daemon=True, name="warmup-judge"))

        if router_model and not shared_router:
            def _warm_router() -> None:
                ok = warm_up_chat_model(self.cfg, router_model, timeout=chat_timeout)
                self._llm_warmup_results["router"] = (router_model, ok)

            threads.append(threading.Thread(target=_warm_router, daemon=True, name="warmup-router"))

        # Chat success cannot establish support for the embeddings endpoint,
        # even when both settings happen to name the same model.
        if embed_model and reply_mode == reply_modes.LOCAL:
            def _warm_embed() -> None:
                try:
                    backend = get_embedding_backend(self.cfg)
                    # Use embed() rather than warm_up() because embedding-only
                    # models (e.g. nomic-embed-text, modernbert) are not served
                    # on the chat endpoint — warm_up() sends a chat completion
                    # which would fail for those models. A single-token embedding
                    # request forces the runtime to load the model the same way.
                    # Embedding probes use the backend's own timeout (15s),
                    # independently of inference routing budgets.
                    result = backend.embed("ping", embed_model)
                    ok = result is not None
                except Exception as exc:
                    debug_log(f"embed warmup failed: {exc}", "voice")
                    ok = False
                self._llm_warmup_results["embed"] = (embed_model, ok)

            threads.append(threading.Thread(target=_warm_embed, daemon=True, name="warmup-embed"))

        for t in threads:
            t.start()

        debug_log(
            f"LLM warmup started (chat={chat_model or 'n/a'}, "
            f"judge={judge_model or 'n/a'}, router={router_model or 'n/a'}, "
            f"embed={embed_model or 'n/a'}, "
            f"shared_judge={shared_judge}, shared_router={shared_router})",
            "voice",
        )
        return threads

    def _weather_example(self, wake_title: str) -> str:
        """Return the weather query example for the startup banner.

        Shows the plain form when a location source is configured, or the
        [your city] placeholder form so the user knows to supply a city.
        """
        location_enabled = getattr(self.cfg, "location_enabled", True)
        location_auto_detect = getattr(self.cfg, "location_auto_detect", True)
        location_ip_address = getattr(self.cfg, "location_ip_address", None)
        location_known = (
            location_enabled
            and (location_auto_detect or bool(location_ip_address))
            and is_location_available()
        )
        if location_known:
            return f"\"How's the weather, {wake_title}?\""
        return f"\"How's the weather in [your city], {wake_title}?\""

    def _init_startup_signals(self) -> None:
        # Set once the microphone permission check is over (or skipped, or start-up ended before it).
        self._microphone_checked = threading.Event()
        # time.monotonic() when the check began (after the device list), None until then.
        self._microphone_check_started_at: Optional[float] = None

    def microphone_check_started_at(self) -> Optional[float]:
        """When the start-up microphone check began (``time.monotonic()``), or None if it has not."""
        return self._microphone_check_started_at

    def wait_until_microphone_checked(self, timeout: float) -> bool:
        """Wait until the start-up microphone check is over; True when it is.

        Until then another thread must not load DLLs: a load racing the check can deadlock on the
        Windows loader lock. After it, loads can overlap Whisper's own.
        """
        return self._microphone_checked.wait(timeout)

    def run(self) -> None:
        """Run capture and release Whisper work on every exit path."""
        from ..tools.confirmation import clear_result_handler, set_result_handler
        handler = self._deliver_confirmed_result
        set_result_handler(handler)
        self._failure_event = DesktopEvent.MICROPHONE_UNAVAILABLE
        try:
            self._run()
        finally:
            if not self._should_stop:
                emit_desktop_event(self._failure_event)
            self._microphone_checked.set()
            self._finish_judge()
            clear_result_handler(handler)
            self._should_stop = True
            self._finish_voice_workers()
            if self._transcription_worker_thread is not None:
                self._finish_transcription_worker()

    def _run(self) -> None:
        """Main voice listening loop."""
        if self._should_stop:
            return
        if sd is None:
            debug_log("sounddevice not available", "voice")
            print("  ❌ Audio system not available - sounddevice failed to load", flush=True)
            return

        # Verify PortAudio is working by querying devices (catches Windows DLL issues)
        try:
            devices = sd.query_devices()
            input_devices = [d for d in devices if d.get('max_input_channels', 0) > 0]
            debug_log(f"PortAudio initialised: {len(input_devices)} input device(s) found", "voice")
            if not input_devices:
                print("  ❌ No microphone found. Please connect a microphone.", flush=True)
                return
        except Exception as e:
            debug_log(f"PortAudio device query failed: {e}", "voice")
            print(f"  ❌ Audio system error: {e}", flush=True)
            print("     PortAudio may not be properly installed", flush=True)
            if sys.platform == 'linux':
                print("     On Linux, ensure PortAudio is installed: sudo apt install libportaudio2", flush=True)
            return

        # Resolve the same input for the permission probe and continuous capture.
        try:
            stream_kwargs = resolve_input_device(sd, self.cfg.voice_device, devices)
        except ValueError as exc:
            print(f'  ❌ {exc}', flush=True)
            debug_log('configured input device did not match an available microphone', 'voice')
            return

        # Windows 11: Test microphone permission by attempting a brief recording
        # This catches privacy settings that silently block audio access.
        # A 5-second timeout prevents indefinite hangs when Windows blocks
        # the audio device at the system level without raising an error.
        # Uses InputStream (not sd.rec) so the stream can be explicitly closed
        # on timeout, avoiding resource leaks that could block later audio init.
        if sys.platform == 'win32':
            self._microphone_check_started_at = time.monotonic()
            try:
                print("  🔐 Checking microphone permission...", flush=True)
                mic_ok = threading.Event()
                mic_error: list = [None]

                def _mic_check():
                    # Deliberately NOT under portaudio_lock: this probe's
                    # open/start can hang indefinitely when Windows blocks
                    # mic access at the system level (that is what the 5s
                    # timeout below is for), and hanging while holding the
                    # process-wide lock would freeze every other audio user
                    # (listener, dictation, TTS). The probe runs once at
                    # startup before the listener's main stream opens, so
                    # the residual open/open race is minimal; the quick
                    # stop/close after a successful start stays guarded.
                    stream = None
                    probe = threading.current_thread()
                    stream_opened(probe)
                    try:
                        stream, _, _ = open_input_stream(
                            sd, self._samplerate, 100, stream_kwargs, serialise=False,
                        )
                        stream.start()
                        time.sleep(0.15)
                        with portaudio_lock:
                            stream.stop()
                            stream.close()
                        stream = None
                        mic_ok.set()
                    except Exception as exc:
                        mic_error[0] = exc
                        if stream is not None:
                            try:
                                with portaudio_lock:
                                    stream.close()
                                stream = None
                            except Exception:
                                pass
                    finally:
                        if stream is None:
                            stream_closed(probe)

                check_thread = threading.Thread(target=_mic_check, daemon=True)
                self._mic_probe_thread = check_thread
                check_thread.start()
                check_thread.join(timeout=5.0)

                if check_thread.is_alive():
                    # Do NOT abort/close the stream from this thread: the
                    # check thread may still be blocked inside start()/stop()
                    # on it, and closing a stream under another thread's feet
                    # is a native use-after-free that aborts the whole app on
                    # Windows (#401). Abandon it — the daemon check thread
                    # will finish the stop/close itself if it ever unblocks.
                    debug_log("microphone permission check timed out after 5s", "voice")
                    print("  ⚠️  Microphone permission check timed out", flush=True)
                    print("     This may indicate Windows is blocking microphone access.", flush=True)
                    print("     Continuing anyway — voice input may not work.", flush=True)
                elif mic_error[0] is not None:
                    e = mic_error[0]
                    error_str = str(e).lower()
                    print(f"  ❌ Microphone permission check failed: {e}", flush=True)
                    if "unapproved" in error_str or "denied" in error_str or "access" in error_str or "-9999" in str(e):
                        print("", flush=True)
                        print("  ┌─────────────────────────────────────────────────────────┐", flush=True)
                        print("  │  🔒 MICROPHONE ACCESS BLOCKED BY WINDOWS               │", flush=True)
                        print("  │                                                         │", flush=True)
                        print("  │  To fix this:                                          │", flush=True)
                        print("  │  1. Open Windows Settings                              │", flush=True)
                        print("  │  2. Go to Privacy & security → Microphone              │", flush=True)
                        print("  │  3. Turn ON 'Microphone access'                        │", flush=True)
                        print("  │  4. Turn ON 'Let apps access your microphone'          │", flush=True)
                        print("  │  5. Turn ON 'Let desktop apps access your microphone'  │", flush=True)
                        print("  │                                                         │", flush=True)
                        print("  │  Then restart Jarvis.                                  │", flush=True)
                        print("  └─────────────────────────────────────────────────────────┘", flush=True)
                        print("", flush=True)
                    return
                elif mic_ok.is_set():
                    print("  ✅ Microphone permission OK", flush=True)
                else:
                    print("  ⚠️  Microphone returned empty audio", flush=True)
            except Exception as e:
                debug_log(f"microphone permission check error: {e}", "voice")
                print(f"  ⚠️  Microphone check error: {e}", flush=True)

        self._microphone_checked.set()
        debug_log("microphone check over; the voice may load alongside Whisper", "voice")

        # Kick off LLM warmups in parallel with Whisper load so the first
        # user engagement doesn't pay cold-load cost on either model. All
        # warmup output (Whisper + LLMs) is indented under this header to
        # visually group the phase.
        print("  🔥 Warming up models...", flush=True)
        self._llm_warmup_started_at = time.time()
        self._llm_warmup_threads = self._start_llm_warmup()
        self._start_speech_detector()
        if self._should_stop:
            return
        if np is not None and getattr(self.cfg, "wake_sound_enabled", False) is True:
            self._start_voice_worker(self._load_wake_sound, "wake-sound-load")

        # Determine and initialise Whisper backend
        self._failure_event = DesktopEvent.SPEECH_UNAVAILABLE
        emit_desktop_event(DesktopEvent.WHISPER_PREPARING)
        self._whisper_backend = self._determine_whisper_backend()
        model_name = getattr(self.cfg, "whisper_model", "small")

        if self._whisper_backend == "mlx":
            if not MLX_WHISPER_AVAILABLE:
                debug_log("MLX Whisper not available", "voice")
                print("  ❌ MLX Whisper not available. Install with: pip install mlx-whisper", flush=True)
                return

            self._mlx_model_repo = _get_mlx_model_repo(model_name)
            print(f"🎤 Preparing Whisper '{model_name}' (Apple Silicon GPU)...", flush=True)

            max_retries = 4
            for attempt in range(max_retries + 1):
                try:
                    from .model_download import prepare_mlx_model
                    # Use the same local path for warmup and subsequent transcriptions
                    # so mlx-whisper reuses its in-memory model cache.
                    self._mlx_model_repo = prepare_mlx_model(_get_mlx_model_repo(model_name))
                    # Pre-load the model by doing a warmup transcription.
                    # Use low-amplitude noise (not silence) so the decoder actually runs —
                    # silent audio trips the no-speech short-circuit and leaves the decode
                    # path cold, so the first real utterance still pays the full cost.
                    if np is not None:
                        rng = np.random.default_rng(0)
                        warmup_audio = rng.standard_normal(16000).astype(np.float32) * 0.01
                        _ = mlx_whisper.transcribe(
                            warmup_audio,
                            path_or_hf_repo=self._mlx_model_repo,
                            language=None,
                        )
                        debug_log(f"MLX Whisper model pre-loaded: repo={self._mlx_model_repo}", "voice")

                    print(f"     🎤 MLX Whisper '{model_name}' ready (Apple Silicon GPU)", flush=True)
                    break
                except Exception as e:
                    error_str = str(e).lower()
                    is_rate_limited = (
                        any(x in error_str for x in ["429", "too many requests", "rate limit"])
                        or getattr(getattr(e, "response", None), "status_code", None) == 429
                    )
                    if is_rate_limited and attempt < max_retries:
                        wait = 2 ** (attempt + 1)
                        debug_log(f"rate limited loading MLX Whisper (attempt {attempt + 1}): {e}", "voice")
                        print(f"  ⏳ Rate limited by HuggingFace, retrying in {wait}s ({attempt + 1}/{max_retries})...", flush=True)
                        time.sleep(wait)
                        continue
                    debug_log(f"failed to initialise MLX Whisper: {e}", "voice")
                    print(f"  ❌ Failed to initialise MLX Whisper: {e}", flush=True)
                    if is_rate_limited:
                        print("  💡 HuggingFace is rate limiting downloads. Please wait a few minutes and restart.", flush=True)
                    return
        else:
            # faster-whisper backend
            WhisperModel = _faster_whisper_model_class()
            if WhisperModel is None:
                debug_log("faster-whisper not available", "voice")
                print("  ❌ faster-whisper not available. Install with: pip install faster-whisper", flush=True)
                return

            device = getattr(self.cfg, "whisper_device", "auto")
            compute = getattr(self.cfg, "whisper_compute_type", "int8")

            # On Windows, probe for CUDA runtime libraries before trying to
            # use them. faster-whisper/CTranslate2 lazily loads cuBLAS and
            # cuDNN during transcription, so without this check a model
            # that loaded fine on cuda will crash on the first audio chunk.
            resolved_device, missing_libs = _probe_windows_cuda_libraries(device)
            if missing_libs:
                _print_cuda_unavailable_hint(missing_libs)
            device = resolved_device

            # Build list of (device, compute_type) combinations to try
            # This handles both compute type fallbacks and CUDA -> CPU fallbacks
            configs_to_try = []

            # Start with preferred config
            compute_types = [compute]
            if compute == "int8":
                compute_types.extend(["float16", "float32"])
            elif compute == "float16":
                compute_types.append("float32")

            # Add preferred device with all compute types
            for ct in compute_types:
                configs_to_try.append((device, ct))

            # If device is "auto" or "cuda", add CPU fallback configs
            # This handles Windows without CUDA libraries
            if device in ("auto", "cuda"):
                for ct in compute_types:
                    configs_to_try.append(("cpu", ct))

            last_error = None
            used_device = device
            used_compute = compute
            for try_device, try_compute in configs_to_try:
                try:
                    cpu_threads = whisper_threads() if try_device in ("cpu", "auto") else 0
                    print(f"     🎤 Loading Whisper '{model_name}' (device={try_device}, compute={try_compute})...", flush=True)
                    self.model = WhisperModel(
                        _faster_whisper_source(model_name), device=try_device, compute_type=try_compute,
                        cpu_threads=cpu_threads,
                    )
                    self._apply_whisper_load_success(
                        model_name, try_device, try_compute,
                        device, compute, cpu_threads,
                    )
                    used_device = try_device
                    used_compute = try_compute
                    last_error = None
                    break
                except Exception as e:
                    last_error = e
                    error_str = str(e).lower()

                    # Check if this is a CUDA/GPU-related error that we should fall back from
                    is_cuda_error = any(x in error_str for x in [
                        "cuda", "cublas", "cudnn", "gpu", "nvidia",
                        ".dll is not found", "library", "ctypes"
                    ])
                    is_compute_error = any(x in error_str for x in [
                        "compute type", "int8", "float16"
                    ])

                    if is_cuda_error or is_compute_error:
                        debug_log(f"config ({try_device}, {try_compute}) failed, trying fallback: {e}", "voice")
                        continue

                    # Check for corrupted model cache (e.g. interrupted download)
                    is_corrupted_cache = "unable to open file" in error_str

                    if is_corrupted_cache:
                        debug_log(f"detected corrupted Whisper model cache: {e}", "voice")
                        print("  ⚠️  Whisper model cache appears corrupted, attempting recovery...", flush=True)

                        cache_cleared = _clear_corrupted_whisper_cache(str(e))
                        if cache_cleared:
                            try:
                                print(f"     🎤 Re-downloading Whisper '{model_name}'...", flush=True)
                                self.model = WhisperModel(
                                    _faster_whisper_source(model_name), device=try_device, compute_type=try_compute,
                                    cpu_threads=cpu_threads,
                                )
                                self._apply_whisper_load_success(
                                    model_name, try_device, try_compute,
                                    device, compute, cpu_threads,
                                    context="recovered",
                                )
                                used_device = try_device
                                used_compute = try_compute
                                last_error = None
                                break
                            except Exception as retry_e:
                                debug_log(f"retry after cache clear also failed: {retry_e}", "voice")
                                print(f"  ❌ Failed to load Whisper model after cache recovery: {retry_e}", flush=True)
                                debug_log("trying next device/compute fallback config", "voice")
                                continue
                        else:
                            debug_log("could not clear corrupted cache automatically", "voice")
                            print(f"  ❌ Failed to load Whisper model: {e}", flush=True)
                            print("  💡 Try manually deleting the Whisper model cache directory and restarting", flush=True)
                            continue
                    # Check for rate limiting (HTTP 429) — check string and response status code
                    # (HfHubHTTPError may carry the status on .response without "429" in str(e))
                    is_rate_limited = (
                        any(x in error_str for x in ["429", "too many requests", "rate limit"])
                        or getattr(getattr(e, "response", None), "status_code", None) == 429
                    )

                    if is_rate_limited:
                        _max_retries = 4
                        _backoff = 2
                        debug_log(f"rate limited loading Whisper model: {e}", "voice")
                        retry_succeeded = False
                        for retry_num in range(1, _max_retries + 1):
                            wait = _backoff ** retry_num
                            print(f"  ⏳ Rate limited by HuggingFace, retrying in {wait}s ({retry_num}/{_max_retries})...", flush=True)
                            time.sleep(wait)
                            try:
                                self.model = WhisperModel(
                                    _faster_whisper_source(model_name), device=try_device, compute_type=try_compute,
                                    cpu_threads=cpu_threads,
                                )
                                self._apply_whisper_load_success(
                                    model_name, try_device, try_compute,
                                    device, compute, cpu_threads,
                                    context="rate-limit retry",
                                )
                                used_device = try_device
                                used_compute = try_compute
                                last_error = None
                                retry_succeeded = True
                                break
                            except Exception as retry_e:
                                debug_log(f"rate-limit retry {retry_num} failed: {retry_e}", "voice")
                                last_error = retry_e
                        if retry_succeeded:
                            break
                        debug_log(f"gave up after {_max_retries} rate-limit retries", "voice")
                        print(f"  ❌ Failed to load Whisper model after {_max_retries} retries: {last_error}", flush=True)
                        print("  💡 HuggingFace is rate limiting downloads. Please wait a few minutes and restart.", flush=True)
                        return
                    else:
                        # For other errors (model not found, etc.), don't try fallbacks
                        debug_log(f"failed to initialise faster-whisper: {e}", "voice")
                        print(f"  ❌ Failed to load Whisper model: {e}", flush=True)
                        return

            if last_error is not None:
                debug_log(f"failed to initialise faster-whisper with any config: {last_error}", "voice")
                print(f"  ❌ Failed to load Whisper model: {last_error}", flush=True)
                return

            if self._should_stop:
                return
            # Warm up faster-whisper so the first real utterance doesn't pay
            # the cold-decode cost. Use low-amplitude noise rather than pure
            # silence — silence trips faster-whisper's no-speech short-circuit
            # and the decoder never actually runs. Mirror the real transcribe
            # parameters so beam search, language detection, and the timestamp
            # path are all exercised here instead of on the user's first word.
            if np is not None and self.model is not None:
                try:
                    cpu_mode = self._whisper_device == "cpu"
                    rng = np.random.default_rng(0)
                    warmup_audio = rng.standard_normal(16000).astype(np.float32) * 0.01
                    try:
                        segments_iter, _ = self.model.transcribe(
                            warmup_audio,
                            language=None,
                            vad_filter=False,
                            condition_on_previous_text=not cpu_mode,
                            without_timestamps=cpu_mode,
                        )
                    except TypeError:
                        segments_iter, _ = self.model.transcribe(warmup_audio, language=None)
                    for _ in segments_iter:
                        pass
                    debug_log("faster-whisper warmup transcription complete", "voice")
                except Exception as e:
                    debug_log(f"faster-whisper warmup failed: {e}", "voice")

        if self._should_stop:
            return
        emit_desktop_event(DesktopEvent.WHISPER_READY)
        # A cloud reply needs no local chat model. Give the parallel
        # probes a short grace period there and let them finish off-path.
        warmup_threads = getattr(self, "_llm_warmup_threads", [])
        if warmup_threads:
            if reply_modes.active_mode() in reply_modes.CLOUD_MODES:
                deadline = time.time() + .25
            else:
                deadline = getattr(self, "_llm_warmup_started_at", time.time()) + 60.
            for t in warmup_threads:
                remaining = max(0.0, deadline - time.time())
                t.join(timeout=remaining)

            still_warming = any(t.is_alive() for t in warmup_threads)
            self._report_llm_warmup()

            if still_warming:
                debug_log("LLM warmup still running, continuing without waiting", "voice")
                print("     ⏳ Some model probes are still running; continuing startup.", flush=True)

        # Audio parameters
        frame_ms = self._configure_audio(int(getattr(self.cfg, "vad_frame_ms", 20)))
        debug_log(f"audio params: sample_rate={self._samplerate}, frame_ms={frame_ms}, frame_samples={self._frame_samples}", "voice")
        debug_log(f"VAD: enabled={bool(self._vad is not None)}, aggressiveness={getattr(self.cfg, 'vad_aggressiveness', 2)}", "voice")

        # Audio device setup
        if self.cfg.voice_debug:
            debug_log("available input devices:", "voice")
            try:
                for idx, dev in enumerate(sd.query_devices()):
                    try:
                        max_in = int(dev.get("max_input_channels", 0))
                    except Exception:
                        max_in = 0
                    if max_in > 0:
                        name = dev.get("name")
                        rate = dev.get("default_samplerate")
                        debug_log(f"  [{idx}] {name} (channels={max_in}, default_sr={rate})", "voice")
            except Exception:
                pass

        # Log which device will be used
        try:
            if "device" in stream_kwargs:
                dev = sd.query_devices(stream_kwargs["device"])
                device_name = dev.get('name', 'Unknown')
                debug_log(f"using input device: {device_name} (index {stream_kwargs['device']})", "voice")
                print(f"  🎤 Using audio device: {device_name}", flush=True)
            else:
                debug_log("using system default input device", "voice")
                try:
                    default_dev = sd.query_devices(sd.default.device[0])
                    print(f"  🎤 Using default device: {default_dev.get('name', 'Unknown')}", flush=True)
                except Exception:
                    print("  🎤 Using system default input device", flush=True)
        except Exception:
            pass

        self._stream_samplerate = self._samplerate
        self._failure_event = DesktopEvent.MICROPHONE_UNAVAILABLE
        open_error = None
        if self._should_stop:
            return
        try:
            channels = self._start_capture(stream_kwargs)
            if self._stream_samplerate != self._samplerate or channels != 1:
                print(f"  🎤 Using {self._stream_samplerate} Hz, {channels} input channel(s); "
                      "converting to mono and resampling for speech recognition", flush=True)
        except Exception as e:
            open_error = e

        if open_error is not None:
            error_msg = str(open_error).lower()
            debug_log(f"failed to open input stream: {open_error}", "voice")

            # Provide helpful error messages for common issues
            if "access" in error_msg or "permission" in error_msg:
                print(f"  ❌ Microphone access denied. Please check: {_get_mic_permission_hint()}", flush=True)
            elif "device" in error_msg and ("use" in error_msg or "busy" in error_msg):
                print("  ❌ Microphone is being used by another application", flush=True)
            elif "device" in error_msg:
                print(f"  ❌ Failed to open microphone: {open_error}", flush=True)
                print("     Try selecting a different audio device in settings", flush=True)
            else:
                print(f"  ❌ Failed to start audio recording: {open_error}", flush=True)
            return

        self._pending_audio = None
        self._callback_count = 0
        self._reset_audio_health()
        debug_log(f"Capture stream: {self._stream_samplerate} Hz, {self._frame_samples} samples per {frame_ms} ms frame", "voice")
        # Main audio processing loop
        try:
            self._start_transcription_worker()
            self._failure_event = DesktopEvent.LISTENER_EXITED
            if not self._should_stop:
                emit_desktop_event(DesktopEvent.LISTENER_READY)

            # Show ready message only after stream is confirmed active
            wake_word = getattr(self.cfg, "wake_word", "jarvis").lower()
            wake_title = wake_word.title()
            print(f"\n{'─' * 50}\n🎙️  Listening! Try:", flush=True)
            print(f"      {self._weather_example(wake_title)}", flush=True)
            print(f"      \"I just ate a Big Mac, {wake_title}.\"", flush=True)
            print(f"      \"What are you thinking, {wake_title}?\"", flush=True)
            print(f"      \"What do you know about me, {wake_title}?\"", flush=True)

            # Small-model disclaimer: SMALL models can't infer your intent
            # from vague prompts, but they can still execute complex flows
            # if you spell out the steps. Assume the model is dumb and lay
            # things out for it. Classification lives in model_variants so
            # it stays in sync when supported models change.
            from ..reply.prompts.model_variants import detect_model_size, ModelSize
            chat_model_name = str(getattr(self.cfg, "llm_chat_model", "") or "").strip()
            if chat_model_name and detect_model_size(chat_model_name) == ModelSize.SMALL:
                print(
                    f"  ⚠️  Small model in use ({chat_model_name}). Assume it can't infer — spell out the steps for anything more involved:",
                    flush=True,
                )
                print(
                    f"      \"Tell me tomorrow's weather, then find local events for tomorrow, then recommend ones that suit the weather, {wake_title}.\"",
                    flush=True,
                )

            # Chrome MCP tip: the chrome MCP exposes a `navigate` tool that
            # takes a URL. Vague phrasing like "Open YouTube" forces the model
            # to guess a URL; "Navigate to youtube.com" maps directly to the
            # tool's argument and is more reliable on small models.
            try:
                from ..tools.registry import get_cached_mcp_tools
                mcp_tool_names = list(get_cached_mcp_tools(wait=False).keys())
                has_chrome_mcp = any("chrome" in name.lower() for name in mcp_tool_names)
            except Exception:
                has_chrome_mcp = False
            if has_chrome_mcp:
                print(
                    f"  🌐 Chrome MCP detected. Name the destination URL so the browser tool can act directly:",
                    flush=True,
                )
                print(
                    f"      \"Navigate to youtube.com, {wake_title}.\"",
                    flush=True,
                )

            # Awake and ready, waiting for the wake word
            set_state(AssistantState.IDLE)

            dictation_paused = False
            while not self._should_stop:
                if self._dictation_active:
                    if not dictation_paused:
                        self._clear_audio_buffers()
                        dictation_paused = True
                    while True:
                        try:
                            self._transcription_results_q.get_nowait()
                        except queue.Empty:
                            break
                    self._check_audio_health()
                    time.sleep(0.05)
                    continue
                dictation_paused = False
                try:
                    result = self._transcription_results_q.get_nowait()
                except queue.Empty:
                    pass
                else:
                    self._handle_transcription_result(result)

                if self._should_stop or self._dictation_active:
                    continue

                self._check_audio_health()
                self._recover_capture()
                self._sync_capture()

                try:
                    item = self._audio_q.get(timeout=0.05 if self._judging else 0.2)
                except queue.Empty:
                    # Critical: Check timeouts even when no audio is being received
                    # This ensures hot window expiry fires reliably
                    self._check_query_timeout()
                    continue

                if self._should_stop or self._dictation_active:
                    continue

                if item is None:
                    # Reset marker
                    if self._rolling is not None:
                        self._rolling.voice.cancel.set()
                        self._rolling = None
                    if (detector := self._silero) is not None:
                        detector.reset()
                    self._pending_audio = None
                    self.is_speech_active = False
                    self._silence_frames = 0
                    self._utterance_frames = []
                    self._pre_roll.clear()
                    continue

                if np is None:
                    continue

                self._consume_audio_block(item)
        finally:
            self._close_capture()

    # Past the utterance cap, how long the cut may wait for a pause between words.
    _UTTERANCE_CAP_GRACE_MS = 500

    def _configure_audio(self, frame_ms: int) -> int:
        """Derive frame-based VAD limits from config; returns the frame duration used."""
        if frame_ms not in (10, 20, 30):
            debug_log(f"Unsupported VAD frame duration {frame_ms}; using 20 ms", "voice")
            frame_ms = 20
        self._frame_ms = frame_ms
        rate = getattr(self, "_stream_samplerate", self._samplerate)
        self._frame_samples = max(1, int(rate * frame_ms / 1000))
        self._pre_roll_max_frames = max(1, int(int(getattr(self.cfg, "vad_pre_roll_ms", 240)) / frame_ms))
        self._endpoint_silence_frames = max(1, int(int(getattr(self.cfg, "endpoint_silence_ms", 600)) / frame_ms))
        # The utterance length limit depends on TTS state at the time of each frame.
        self._normal_max_utt_frames = max(1, int(int(getattr(self.cfg, "max_utterance_ms", 12000)) / frame_ms))
        self._tts_max_utt_frames = max(1, int(int(getattr(self.cfg, "tts_max_utterance_ms", 3000)) / frame_ms))
        self._cap_grace_frames = max(1, self._UTTERANCE_CAP_GRACE_MS // frame_ms)
        return frame_ms

    def _consume_audio_block(self, item) -> None:
        """Process one block taken from the capture queue, timed from when it was captured.

        Each block holds one frame, so the blocks still queued behind it say
        how long ago it was captured. Speech timing, echo flags and hot-window
        checks then use capture time even when the listener fell behind (for
        example while the intent judge decided an earlier utterance).
        """
        lag = self._audio_q.qsize() * getattr(self, "_frame_ms", 20) / 1000.0
        self._process_audio_block(item, captured_at=time.time() - lag)

    def _capture_backlog_pending(self) -> bool:
        """True while captured audio waits to be processed (more than about 100 ms of it)."""
        frame_ms = getattr(self, "_frame_ms", 20)
        return self._audio_q.qsize() > max(1, 100 // frame_ms)

    def _process_audio_block(self, item, captured_at: Optional[float] = None) -> None:
        """Run VAD and utterance assembly over one captured audio block."""
        frame_timestamp = time.time() if captured_at is None else captured_at
        owner = self._sync_capture()
        if owner is not None and owner.session and not owner.level:
            return
        if isinstance(item, _Captured):
            if item.owner is not owner:
                return
            playback = item.playback
        else:
            playback = self.echo_detector.playback
            if playback and playback.finish and frame_timestamp >= playback.finish + self.echo_detector.echo_tolerance:
                playback = None
        for frame in self._audio_frames(item):
            if owner is not self._current_owner():
                return
            # VAD decision
            is_voice = self._is_speech_frame(frame, captured_at=frame_timestamp)
            if is_voice and frame_timestamp < self._background_until:
                if self._recent_audio_energy[-1] < self._background_level:
                    is_voice = False
                else:
                    self._background_until = 0.
            self._speech_frames_seen += int(is_voice)
            if is_voice:
                self._last_voice_frame_time = frame_timestamp
            if self._wake_sound is not None:
                self._listen_for_wake_sound(frame, frame_timestamp)

            if owner is not None and owner.session:
                from .rolling import prepare
                prepare(self)
            was_active = self.is_speech_active
            if is_voice:
                if not was_active:
                    self.is_speech_active = True
                    if self._progress and not self.tts.is_speaking():
                        self._progress.stop()

                    # Backdate start time by pre-roll duration — the
                    # actual speech onset was before VAD triggered.
                    pre_roll_sec = len(self._pre_roll) * self._frame_ms / 1000.0
                    utterance_start_time = frame_timestamp - pre_roll_sec

                    # Track utterance timing for echo detection
                    self.echo_detector.track_utterance_timing(utterance_start_time, 0.0)
                    self._utterance_onset_time = frame_timestamp
                    self._playback, self._mixed_playback = playback, False
                    if owner is not None and owner.session:
                        from .rolling import begin
                        self._rolling = begin(self)
                        if self._rolling is None:
                            self._clear_audio_buffers(drain=False)
                            return
                    elif getattr(self.cfg, "speech_detector", None) == "auto" and self._vad is not None:
                        from .turn_end import StableSpeech
                        self._stability = StableSpeech(frame_timestamp, self.state_manager.voice_collect_seconds)

                if playback:
                    if self._playback and self._playback.start != playback.start:
                        self._mixed_playback = True
                    self._playback = playback
                if self._pre_roll:
                    self._utterance_frames.extend(self._pre_roll)
                    self._pre_roll.clear()
                self._utterance_frames.append(frame.copy())
                self._silence_frames = 0
            else:
                # Silero can hold silence over the start of a word, including
                # after a pause within a phrase. Keep one window of native audio.
                keep = 0 if was_active else self._pre_roll_max_frames
                if was_active and self._rolling is not None:
                    # Preserve quiet consonants and word boundaries between live readings.
                    keep = self._endpoint_silence_frames
                if (detector := self._silero) is not None:
                    window_frames = (detector.window_ms + self._frame_ms - 1) // self._frame_ms
                    keep = max(keep, window_frames)
                if keep:
                    self._pre_roll.append(frame.copy())
                while len(self._pre_roll) > keep:
                    self._pre_roll.popleft()
                if was_active:
                    self._silence_frames += 1

            if was_active:
                # The length cap applies even while speech continues: Jarvis's own
                # echo keeps the VAD voiced during TTS, and the shorter cap then
                # gets a spoken stop to Whisper promptly. Past the cap the cut
                # waits for a pause between words; with none, it is forced after
                # the grace and the tail is carried into the next utterance so a
                # word split by the cut is heard whole there.
                current_max_frames = self._tts_max_utt_frames if (self.tts and self.tts.is_speaking()) else self._normal_max_utt_frames
                frames = len(self._utterance_frames)
                cut_in_pause = frames >= current_max_frames and not is_voice
                forced_cut = (frames >= current_max_frames + self._cap_grace_frames
                              or self._rolling is not None and self._rolling.at_limit(frame_timestamp))
                settled = self._rolling is not None and not forced_cut and self._rolling.tick(frame_timestamp)
                if self._silence_frames >= self._endpoint_silence_frames or cut_in_pause or forced_cut or settled:
                    if self._rolling is not None and not settled and self._silence_frames < self._endpoint_silence_frames:
                        self._rolling.voice.cut = True
                    if forced_cut and is_voice:
                        self._pre_roll.extend(self._utterance_frames[-self._pre_roll_max_frames:])
                        debug_log(f"utterance cut at {frames * self._frame_ms} ms while speech continues", "voice")
                    if self._rolling is not None:
                        while len(self._pre_roll) > self._pre_roll_max_frames:
                            self._pre_roll.popleft()
                    self._finalize_utterance(end_time=frame_timestamp)

            if self.is_speech_active and self._stability and self._recent_audio_energy:
                if self._stability.observe(self._recent_audio_energy[-1], frame_timestamp) and is_voice:
                    self._probe_endpoint(frame_timestamp)
            self._barge_in_tick(is_voice)

            # Check for query timeouts
            self._check_query_timeout()

    def _can_probe(self) -> bool:
        from ..autopilot import session
        from ..tools.confirmation import get_confirmation_store

        return (self._rolling is None and self._playback is None and self._capture_owner is self._current_owner()
                and not self._reply_active() and self._judging is None and not session.active()
                and not get_confirmation_store().has_pending_voice()
                and self.echo_detector._tts_start_time < self._utterance_onset_time
                and (not self.echo_detector._last_tts_finish_time or self._utterance_onset_time >=
                     self.echo_detector._last_tts_finish_time + self.echo_detector.echo_tolerance))

    def _probe_endpoint(self, captured: float) -> None:
        """Submit at most one snapshot to the ordinary serial Whisper worker."""
        if (self._transcription_jobs_q.unfinished_tasks or not self._transcription_results_q.empty()
                or self._capture_backlog_pending() or not self._can_probe()):
            return
        # Leave pre-roll before the foreground voice. A distant conversation may
        # already have held the detector open for seconds before the wake word.
        frames = np.asarray(self._utterance_frames)
        levels = np.sqrt(np.mean(frames * frames, axis=1))
        foreground = np.flatnonzero(levels >= self._stability.peak * .45)
        start = max(0, int(foreground[0]) - max(self._pre_roll_max_frames, 400 // self._frame_ms)) if foreground.size else 0
        audio = _resample(frames[start:].ravel(), self._stream_samplerate, 16000)
        self._transcription_jobs_q.put_nowait(_TranscriptionJob(
            audio, self.echo_detector._utterance_start_time, captured, self._stability.last_loud,
            self._calculate_audio_energy(self._utterance_frames[-10:]), self._dictation_generation,
            False, self.echo_detector._tts_start_time, self._utterance_onset_time, probe=True, owner=self._capture_owner))
        self._stability.submitted(captured)

    def _stable_endpoint(self, result: _TranscriptionResult) -> bool:
        check = self._stability
        if (not check or not self.is_speech_active or check.onset != result.voice_onset_time
                or not self._can_probe()):
            return False
        names = [self.cfg.wake_word, *self.cfg.wake_aliases]
        words = tuple(_words(result.text))
        if (result.speaker_verdict is Verdict.OTHER or not _words(_leading_request(result.text, names))
                or result.low_confidence_events or self._capture_backlog_pending()):
            words = ()
        if not check.stable(words, result.end_time):
            return False
        debug_log("foreground speech stable over the collection pause", "voice")
        self._background_level = check.peak * .45
        self._background_until = time.time() + 1.
        self._pre_roll.extend(self._utterance_frames[-self._pre_roll_max_frames:])
        self._stability = None
        self._utterance_frames = []
        self.is_speech_active = False
        self._silence_frames = 0
        self._last_voice_frame_time = check.last_loud
        if (detector := self._silero) is not None:
            detector.reset()
        return True

    def _finalize_utterance(self, end_time: Optional[float] = None) -> None:
        rolling, self._rolling = self._rolling, None
        if not self._queue_utterance(rolling, end_time) and rolling:
            rolling.voice.close()

    def _queue_utterance(self, rolling, end_time: Optional[float]) -> Optional[bool]:
        """Queue a completed utterance for serial transcription; ``end_time`` is its capture time."""
        playback, self._playback = self._playback, None
        if self._mixed_playback or self._capture_owner is not self._current_owner():
            self._clear_audio_buffers(drain=False)
            return
        self._stability = None
        if (detector := self._silero) is not None:
            detector.reset()
        self._barge_in_voiced_frames = 0
        self._barge_in_next_check = 0
        self._barge_in_passes = 0
        if self._should_stop or self._dictation_active:
            self.is_speech_active = False
            self._silence_frames = 0
            self._utterance_frames = []
            return
        if np is None or not self._utterance_frames:
            self.is_speech_active = False
            self._silence_frames = 0
            self._utterance_frames = []
            return

        # Track when utterance ends - but don't overwrite global timing yet
        utterance_end_time = time.time() if end_time is None else end_time
        utterance_start_time = self.echo_detector._utterance_start_time
        # The start is backdated by the pre-roll; the voice onset travels with the
        # job so echo rejection can tell when voice was actually heard.
        voice_onset_time = self._utterance_onset_time or utterance_start_time
        speech_end_time = self._last_voice_frame_time or utterance_end_time
        TurnLatency(speech_end_time).mark("utterance finalised (VAD endpoint silence)")

        if self.cfg.voice_debug:
            utterance_duration = utterance_end_time - utterance_start_time if utterance_start_time > 0 else 0
            start_time_str = datetime.fromtimestamp(utterance_start_time).strftime('%H:%M:%S.%f')[:-3] if utterance_start_time > 0 else "N/A"
            end_time_str = datetime.fromtimestamp(utterance_end_time).strftime('%H:%M:%S.%f')[:-3]
            debug_log(f"utterance captured: duration={utterance_duration:.2f}s (started: {start_time_str}, ended: {end_time_str})", "voice")

        # The intent judge extracts the relevant query from the full utterance.
        try:
            audio = np.concatenate(self._utterance_frames, axis=0).flatten()
        except Exception:
            audio = None

        # Calculate energy before clearing frames for transcript processing
        utterance_energy = self._calculate_audio_energy(self._utterance_frames[-10:] if self._utterance_frames else [])

        # Reset state before processing
        self.is_speech_active = False
        self._silence_frames = 0
        self._utterance_frames = []

        if audio is None or audio.size == 0:
            return

        # Resample to Whisper's expected rate if the stream ran at a different rate
        stream_rate = getattr(self, "_stream_samplerate", self._samplerate)
        if stream_rate != 16000:
            audio = _resample(audio, stream_rate, 16000)

        # Filter short audio
        audio_duration = len(audio) / 16000
        min_duration = getattr(self.cfg, "whisper_min_audio_duration", 0.3)
        if audio_duration < min_duration:
            debug_log(f"audio too short ({audio_duration:.2f}s < {min_duration}s), ignoring", "voice")
            self.state_manager.check_hot_window_expiry(self.cfg.voice_debug)
            return

        job = _TranscriptionJob(
            audio=audio,
            live=rolling.voice if rolling else None,
            owner=self._capture_owner, playback=playback,
            start_time=utterance_start_time,
            end_time=utterance_end_time,
            speech_end_time=speech_end_time,
            energy=utterance_energy,
            dictation_generation=self._dictation_generation,
            captured_during_tts=playback is not None or (
                self.echo_detector._tts_start_time > 0
                and utterance_end_time >= self.echo_detector._tts_start_time
                and (
                    (self.tts is not None and self.tts.is_speaking())
                    or utterance_start_time < (
                        self.echo_detector._last_tts_finish_time
                        + self.echo_detector.echo_tolerance
                    )
                )
            ),
            voice_onset_time=voice_onset_time,
            captured_tts_start_time=playback.start if playback else self.echo_detector._tts_start_time,
        )
        try:
            self._transcription_jobs_q.put_nowait(job)
            return True
        except queue.Full:
            debug_log("transcription backlog full; utterance discarded", "voice")
            print("  ⚠️  Whisper is behind; this utterance was not transcribed.", flush=True)
            self.state_manager.check_hot_window_expiry(self.cfg.voice_debug)

    def _transcribe_audio(self, audio, *, private=False, live=False) -> tuple[str, Optional[str], tuple[LowConfidenceEvent, ...]]:
        """Run Whisper and return filtered text, language and rejection events."""
        language = getattr(self.cfg, "whisper_language", "")
        language = (language.strip().lower() or None) if isinstance(language, str) else None
        hints_enabled = getattr(self.cfg, "whisper_hints_enabled", False) is True
        detected = None
        low_confidence_events = []
        try:
            if self._whisper_backend == "mlx":
                # MLX Whisper transcription
                with self.transcribe_lock:
                    result = mlx_whisper.transcribe(
                        audio,
                        path_or_hf_repo=self._mlx_model_repo,
                        language=language,
                    )

                # Capture Whisper's auto-detected language (ISO-639-1) so
                # downstream tools can pick locale-appropriate resources.
                detected = result.get("language")

                # Filter segments by confidence (MLX Whisper returns segments with avg_logprob)
                min_confidence = getattr(self.cfg, "whisper_min_confidence", 0.3)
                marginal_threshold = min_confidence / 3  # Show user-visible log for marginal confidence
                no_speech_threshold = getattr(self.cfg, "whisper_no_speech_threshold", 0.5)
                segments = result.get("segments", [])

                if segments:
                    filtered_texts = []
                    for seg in segments:
                        avg_logprob = seg.get("avg_logprob", 0)
                        no_speech_prob = seg.get("no_speech_prob", 0)

                        # Convert avg_logprob to confidence (typically -1 to 0, so add 1)
                        confidence = min(1.0, max(0.0, avg_logprob + 1.0))

                        # Hard filter: high no_speech_prob means no real speech regardless of logprob.
                        if is_whisper_hallucination(no_speech_prob, no_speech_threshold):
                            debug_log(f"MLX segment filtered (no_speech_prob={no_speech_prob:.2f})", "voice")
                            continue

                        if confidence < min_confidence:
                            low_confidence_events.append(LowConfidenceEvent(
                                confidence, seg.get("text", "") if not private and self.on_low_confidence is not None else ""))
                            if confidence >= marginal_threshold and not hints_enabled and not private:
                                preview = seg.get("text", "").strip()[:50]
                                print(f'🔇 Low confidence ({confidence:.2f}): "{preview}..."', flush=True)
                            else:
                                # Very low confidence - debug only
                                debug_log(f"MLX segment filtered (confidence={confidence:.2f})", "voice")
                            continue

                        filtered_texts.append(seg.get("text", ""))

                    text = " ".join(filtered_texts).strip()
                else:
                    # Fallback to full text if no segments
                    text = result.get("text", "").strip()
            else:
                # faster-whisper transcription
                if language and language not in self.model.supported_languages:
                    language = None
                short_command = hints_enabled or self._whisper_device == "cpu"
                options = {}
                if hints_enabled:
                    from .transcription_hints import command_hints

                    hints = command_hints(self.cfg)
                    debug_log(f"Whisper command hints: {len(hints)}", "voice")
                    options.update(beam_size=5, hotwords=", ".join(hints) or None)
                with self.transcribe_lock:
                    model = self.model
                    if live and hasattr(model, "feature_extractor") and len(audio) <= 13 * 16000:
                        # faster-whisper mutates its extractor's padding. Keep the weights shared and
                        # the shorter padding private to this utterance, including during lazy decoding.
                        from copy import copy
                        model = copy(model)
                        model.feature_extractor = copy(model.feature_extractor)
                        options["chunk_length"] = max(6, math.ceil(len(audio) / 16000) + 1)
                    try:
                        segments, _info = model.transcribe(
                            audio, language=language, vad_filter=False,
                            condition_on_previous_text=not short_command,
                            without_timestamps=short_command, **options,
                        )
                    except TypeError:
                        segments, _info = self.model.transcribe(audio, language=language)
                    segments_list = list(segments)
                # Capture the detected language (faster-whisper exposes it
                # on the info object). Guard against older API variants
                # where the attribute may be absent.
                detected = getattr(_info, "language", None)
                filtered_segments, low_confidence_events = self._filter_noisy_segments(segments_list, private=private)
                text = " ".join(seg.text for seg in filtered_segments).strip()
        except Exception as e:
            error = type(e).__name__
            debug_log(f"transcription error: {error}", "voice")
            if sys.platform == 'win32':
                print(f"  ❌ Whisper error: {error}", flush=True)
            return "", None, ()
        return text, detected if isinstance(detected, str) and detected else None, tuple(low_confidence_events)
