"""
Dictation Engine — hold a hotkey to record speech, release to paste transcription.

Completely independent from the assistant pipeline (no wake words, intent judge,
profiles, or TTS). Uses a shared Whisper model reference to avoid double memory.
"""

from __future__ import annotations

import contextlib
import io
import math
import os
import platform
import struct
import sys
import threading
import time
from typing import Any, Callable, Optional

from .. import voice_levels
from ..debug import debug_log
from ..utils.audio_lock import portaudio_lock, stream_closed, stream_opened
from ..utils.audio_capture import import_sounddevice, mono_capture, open_input_stream, resolve_input_device
from .history import DictationHistory

# Optional imports — graceful degradation when dependencies are missing.
# sounddevice raises OSError (not ImportError) when the PortAudio shared
# library itself is missing, so both must be treated as "no audio".
try:
    sd = import_sounddevice()
    import numpy as np
except (ImportError, OSError) as _audio_import_error:
    sd = None
    np = None
    debug_log(f"audio backend unavailable, dictation disabled: {_audio_import_error!r}", "dictation")

# pynput can fail with non-ImportError exceptions too (e.g. no X display
# on headless Linux), and a broken hotkey backend must not crash the app.
try:
    from pynput import keyboard as pynput_keyboard
except Exception as _pynput_import_error:
    pynput_keyboard = None
    debug_log(f"pynput unavailable, dictation hotkey disabled: {_pynput_import_error!r}", "dictation")


# ---------------------------------------------------------------------------
# Beep generation
# ---------------------------------------------------------------------------

def _generate_beep_wav(freq: float = 520, duration: float = 0.10) -> bytes:
    """Generate a short beep as in-memory WAV bytes."""
    sample_rate = 44100
    num_samples = int(sample_rate * duration)
    samples: list[int] = []

    for i in range(num_samples):
        t = i / sample_rate
        attack = 1 - math.exp(-t * 800)
        decay = math.exp(-t * 30)
        envelope = attack * decay
        sample = envelope * math.sin(2 * math.pi * freq * t)
        sample_int = int(sample * 32767 * 0.6)
        samples.append(max(-32768, min(32767, sample_int)))

    buf = io.BytesIO()
    num_channels = 1
    bits = 16
    byte_rate = sample_rate * num_channels * bits // 8
    block_align = num_channels * bits // 8
    data_size = num_samples * block_align

    buf.write(b"RIFF")
    buf.write(struct.pack("<I", 36 + data_size))
    buf.write(b"WAVE")
    buf.write(b"fmt ")
    buf.write(struct.pack("<I", 16))
    buf.write(struct.pack("<H", 1))
    buf.write(struct.pack("<H", num_channels))
    buf.write(struct.pack("<I", sample_rate))
    buf.write(struct.pack("<I", byte_rate))
    buf.write(struct.pack("<H", block_align))
    buf.write(struct.pack("<H", bits))
    buf.write(b"data")
    buf.write(struct.pack("<I", data_size))
    for s in samples:
        buf.write(struct.pack("<h", s))

    return buf.getvalue()


_START_BEEP: Optional[bytes] = None
_STOP_BEEP: Optional[bytes] = None
_NOT_READY_BEEP: Optional[bytes] = None


def _get_start_beep() -> bytes:
    global _START_BEEP
    if _START_BEEP is None:
        _START_BEEP = _generate_beep_wav(freq=700, duration=0.08)
    return _START_BEEP


def _get_stop_beep() -> bytes:
    global _STOP_BEEP
    if _STOP_BEEP is None:
        _STOP_BEEP = _generate_beep_wav(freq=440, duration=0.10)
    return _STOP_BEEP


def _get_not_ready_beep() -> bytes:
    global _NOT_READY_BEEP
    if _NOT_READY_BEEP is None:
        _NOT_READY_BEEP = _generate_beep_wav(freq=260, duration=0.18)
    return _NOT_READY_BEEP


def _play_beep(wav_data: bytes) -> None:
    """Play a beep non-blockingly on the current platform."""
    system = platform.system().lower()
    try:
        if system == "windows":
            import winsound
            winsound.PlaySound(wav_data, winsound.SND_MEMORY | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        elif sd is not None and np is not None:
            # Cross-platform fallback via sounddevice
            _play_beep_sd(wav_data)
    except Exception as exc:
        debug_log(f"beep playback failed: {exc}", "dictation")


def _play_beep_sd(wav_data: bytes) -> None:
    """Play WAV bytes via sounddevice (blocking but short)."""
    # Parse minimal WAV to extract PCM data
    # Skip to 'data' chunk
    idx = wav_data.find(b"data")
    if idx < 0:
        return
    data_start = idx + 8  # skip 'data' + size u32
    pcm = wav_data[data_start:]
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    # sd.play opens and closes a stream internally — lifecycle work that
    # must be serialised with every other PortAudio user (see audio_lock).
    with portaudio_lock:
        with _suppress_stderr():
            sd.play(samples, samplerate=44100, blocking=True)


# ---------------------------------------------------------------------------
# Clipboard / paste helpers
# ---------------------------------------------------------------------------

def _clipboard_paste(text: str) -> None:
    """Copy *text* to clipboard and simulate Ctrl+V (Cmd+V on macOS)."""
    if not text:
        return

    system = platform.system().lower()

    # --- put text on clipboard ---
    try:
        if system == "windows":
            _clipboard_windows(text)
        elif system == "darwin":
            _clipboard_macos(text)
        else:
            _clipboard_linux(text)
        debug_log(f"clipboard set ({len(text)} chars)", "dictation")
    except Exception as exc:
        debug_log(f"clipboard write failed: {exc}", "dictation")
        return

    # --- simulate paste keystroke ---
    # Delay to ensure all hotkey modifiers are fully released before pasting.
    time.sleep(0.2)

    # On macOS, use CGEvent API directly — avoids pynput modifier state
    # conflicts and doesn't need separate osascript permissions.
    if system == "darwin":
        global _accessibility_warned
        if not _accessibility_warned and not _check_macos_accessibility():
            _accessibility_warned = True
            debug_log(
                "Accessibility permission required for paste — "
                "opened System Settings. Grant permission and restart Jarvis.",
                "dictation",
            )
            return
        if _paste_cgevent():
            debug_log("paste sent via CGEvent", "dictation")
            return
        debug_log("CGEvent paste failed, falling back to pynput", "dictation")

    if pynput_keyboard is None:
        debug_log("pynput unavailable — cannot simulate paste", "dictation")
        return

    ctrl = pynput_keyboard.Controller()
    mod = pynput_keyboard.Key.cmd if system == "darwin" else pynput_keyboard.Key.ctrl

    # Explicitly release common modifiers so the OS doesn't see e.g.
    # Ctrl+Alt+Cmd+V instead of just Cmd+V.
    try:
        for release_key in (
            pynput_keyboard.Key.ctrl_l,
            pynput_keyboard.Key.ctrl_r,
            pynput_keyboard.Key.alt_l,
            pynput_keyboard.Key.alt_r,
            pynput_keyboard.Key.shift_l,
            pynput_keyboard.Key.shift_r,
            pynput_keyboard.Key.cmd,
            pynput_keyboard.Key.cmd_r,
        ):
            try:
                ctrl.release(release_key)
            except Exception:
                pass
    except Exception:
        pass

    time.sleep(0.05)
    try:
        ctrl.press(mod)
        ctrl.tap("v")
        ctrl.release(mod)
        debug_log("paste keystroke sent via pynput", "dictation")
    except Exception as exc:
        debug_log(f"paste keystroke failed: {exc}", "dictation")


def _clipboard_windows(text: str) -> None:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    # Set proper return/argument types so handles aren't truncated on 64-bit.
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HANDLE]
    kernel32.GlobalFree.restype = wintypes.HANDLE

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    if not user32.OpenClipboard(None):
        raise OSError("OpenClipboard failed")
    try:
        user32.EmptyClipboard()
        encoded = text.encode("utf-16-le") + b"\x00\x00"
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not h:
            raise OSError("GlobalAlloc failed")
        ptr = kernel32.GlobalLock(h)
        if not ptr:
            kernel32.GlobalFree(h)
            raise OSError("GlobalLock failed")
        ctypes.memmove(ptr, encoded, len(encoded))
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            kernel32.GlobalFree(h)
            raise OSError("SetClipboardData failed")
    finally:
        user32.CloseClipboard()


def _clipboard_macos(text: str) -> None:
    import subprocess
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)


def _check_macos_accessibility() -> bool:
    """Check if the process has macOS Accessibility permission.

    Returns True if granted, False if not. On first denial, opens
    System Settings to the Accessibility pane so the user can grant it.
    """
    try:
        import ctypes
        ats = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        # AXIsProcessTrusted() -> Boolean
        ats.AXIsProcessTrusted.restype = ctypes.c_bool
        trusted = ats.AXIsProcessTrusted()
        if not trusted:
            debug_log("Accessibility permission not granted — opening System Settings", "dictation")
            import subprocess
            subprocess.Popen([
                "open",
                "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
            ])
        return trusted
    except Exception as exc:
        debug_log(f"Accessibility check failed: {exc}", "dictation")
        return True  # Assume granted if check fails


# Track whether we've already warned about Accessibility
_accessibility_warned = False


def _paste_cgevent() -> bool:
    """Use macOS CGEvent API to send Cmd+V — avoids pynput modifier conflicts."""
    try:
        import ctypes

        # Load frameworks by absolute path (find_library can miss them)
        cg = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        )
        cf = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )

        # CGEventCreateKeyboardEvent(source, virtualKey, keyDown) -> CGEventRef
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool,
        ]
        # CGEventSetFlags(event, flags)
        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        # CGEventPost(tap, event)
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        # CFRelease(cf) — lives in CoreFoundation
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        kCGHIDEventTap = 0
        kVK_V = 9  # macOS virtual keycode for 'v'
        kCGEventFlagMaskCommand = 0x100000

        # Key down with Cmd
        event_down = cg.CGEventCreateKeyboardEvent(None, kVK_V, True)
        if not event_down:
            debug_log("CGEvent: failed to create key-down event", "dictation")
            return False
        cg.CGEventSetFlags(event_down, kCGEventFlagMaskCommand)
        cg.CGEventPost(kCGHIDEventTap, event_down)
        cf.CFRelease(event_down)

        time.sleep(0.01)

        # Key up with Cmd
        event_up = cg.CGEventCreateKeyboardEvent(None, kVK_V, False)
        if not event_up:
            debug_log("CGEvent: failed to create key-up event", "dictation")
            return False
        cg.CGEventSetFlags(event_up, kCGEventFlagMaskCommand)
        cg.CGEventPost(kCGHIDEventTap, event_up)
        cf.CFRelease(event_up)

        return True
    except Exception as exc:
        debug_log(f"CGEvent paste failed: {exc}", "dictation")
        return False


def _clipboard_linux(text: str) -> None:
    import shutil
    import subprocess
    for cmd in ("xclip", "xsel", "wl-copy"):
        path = shutil.which(cmd)
        if path:
            args = [path]
            if cmd == "xclip":
                args += ["-selection", "clipboard"]
            elif cmd == "xsel":
                args += ["--clipboard", "--input"]
            subprocess.run(args, input=text.encode("utf-8"), check=True)
            return
    debug_log("no clipboard tool found (xclip/xsel/wl-copy)", "dictation")


# ---------------------------------------------------------------------------
# C-level stderr suppression (for PortAudio warnings)
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _suppress_stderr():
    """Temporarily redirect C-level stderr to /dev/null.

    PortAudio logs warnings like ``||PaMacCore (AUHAL)|| Error on line …``
    directly to file descriptor 2. Python's contextlib.redirect_stderr only
    catches Python-level writes, so we dup the real fd instead.
    """
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        old_stderr = os.dup(2)
        os.dup2(devnull, 2)
        os.close(devnull)
    except Exception:
        yield
        return
    try:
        yield
    finally:
        os.dup2(old_stderr, 2)
        os.close(old_stderr)


# ---------------------------------------------------------------------------
# Audio resampling
# ---------------------------------------------------------------------------

def audio_has_speech(audio, rate: int, min_energy: float) -> bool:
    """Whether the audio holds speech at all. Whisper turns silence and room noise into invented
    phrases ("Thanks for watching!"), so audio without speech is never sent to it.

    Uses the Silero detector that ships with faster-whisper (local, offline), which hears quiet
    speech and ignores noise regardless of level. Without it, a 30 ms window must reach the level
    the voice listener counts as speech (``voice_min_energy``)."""
    import numpy as np

    samples = np.asarray(audio, dtype="float32").ravel()
    if samples.size == 0:
        return False
    if rate == 16000:
        try:
            from faster_whisper.vad import VadOptions, get_speech_timestamps
        except Exception:
            pass
        else:
            try:
                return bool(get_speech_timestamps(samples, VadOptions()))
            except Exception as exc:
                debug_log(f"dictation speech detector failed ({type(exc).__name__})", "dictation")
    window = max(1, int(rate * 0.03))
    if samples.size < window:
        samples = np.pad(samples, (0, window - samples.size))
    frames = samples[: samples.size - samples.size % window].reshape(-1, window)
    return float(np.sqrt((frames ** 2).mean(axis=1)).max()) >= min_energy


def _resample(audio, from_rate: int, to_rate: int):
    """Resample a 1-D float32 numpy array from *from_rate* to *to_rate*."""
    if from_rate == to_rate or np is None:
        return audio
    duration = len(audio) / from_rate
    target_len = int(duration * to_rate)
    # Linear interpolation — good enough for speech fed to Whisper
    indices = np.linspace(0, len(audio) - 1, target_len)
    return np.interp(indices, np.arange(len(audio)), audio).astype(np.float32)


# ---------------------------------------------------------------------------
# Custom dictionary & LLM post-processing
# ---------------------------------------------------------------------------

def _apply_custom_dictionary(text: str, dictionary: list) -> str:
    """Apply custom dictionary corrections to transcribed text.

    Each entry in *dictionary* is a string. The dictionary is used to fix
    common mis-transcriptions (e.g. "Jarvice" → "Jarvis") by doing
    case-insensitive replacement.  Entries can be ``"wrong -> right"`` pairs
    or single terms that Whisper should have produced verbatim.
    """
    for entry in dictionary:
        if not isinstance(entry, str):
            continue
        if " -> " in entry:
            wrong, _, right = entry.partition(" -> ")
            wrong, right = wrong.strip(), right.strip()
            if wrong and right:
                # Case-insensitive whole-word replacement
                import re
                text = re.sub(
                    r"(?i)\b" + re.escape(wrong) + r"\b",
                    right,
                    text,
                )
    return text


def _llm_clean_dictation(text: str, cfg, *, thinking: bool = False, log_text: bool = True) -> str:
    """Use the configured chat backend to remove filler words and tidy
    dictation output, on the background tier. Falls back to the original
    text if the LLM is unreachable, slow, or returns nothing usable.
    ``log_text`` is False for a capture, whose text must never reach the log."""
    if cfg is None:
        return text

    from ..llm import Tier, get_llm_backend, resolve_model

    system_prompt = (
        "Clean dictated text by removing filler words, hesitations, and false "
        "starts. Keep the meaning and language identical. Return ONLY the "
        "cleaned text, nothing else."
    )
    # Filler removal is a rewrite task, not a classification: the output
    # scales with the dictated text, so a fixed token cap would silently
    # truncate long dictations (the tail would be pasted half-cleaned or
    # lost). Cap proportionally instead — ~2x the input's token estimate
    # (≈ len/4) with a floor, so short utterances stay bounded while long
    # ones are never cut. The 5s timeout is the real anti-runaway backstop.
    cap = max(64, len(text) // 2)
    try:
        cleaned = get_llm_backend(cfg).direct(
            resolve_model(cfg, Tier.BACKGROUND), system_prompt, text,
            timeout_sec=5.0,
            thinking=thinking,
            max_tokens=cap,
        )
        if cleaned and cleaned.strip():
            cleaned = cleaned.strip()
            if log_text:
                debug_log(f"LLM filler removal: {text!r} → {cleaned!r}", "dictation")
            else:
                debug_log("LLM filler removal applied", "dictation")
            return cleaned
    except Exception as exc:
        debug_log(f"LLM filler removal failed (using raw text): {exc}", "dictation")
    return text


# ---------------------------------------------------------------------------
# Hotkey string parsing
# ---------------------------------------------------------------------------

_MODIFIER_MAP = {
    "ctrl": "ctrl_l",
    "shift": "shift_l",
    "alt": "alt_l",
    "cmd": "cmd",
    "super": "cmd",
    "win": "cmd",
}


def format_hotkey_display(combo: str) -> str:
    """Format a hotkey string for human-readable display.

    On Windows, ``cmd`` is shown as ``Win``.  On macOS, ``cmd`` stays as
    ``Cmd`` and ``alt`` becomes ``Option``.  Key parts are title-cased and
    joined with `` + ``.
    """
    system = platform.system().lower()
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]

    display_parts: list[str] = []
    for part in parts:
        if part in ("cmd", "super", "win"):
            if system == "windows":
                display_parts.append("Win")
            else:
                display_parts.append("Cmd")
        elif part == "alt" and system == "darwin":
            display_parts.append("Option")
        else:
            display_parts.append(part.capitalize())

    return " + ".join(display_parts)


def parse_hotkey(combo: str):
    """Parse a hotkey string like ``'ctrl+shift+d'`` into pynput key objects.

    Returns a tuple of ``(frozenset_of_modifiers, trigger_key_or_None)``.
    Modifier-only combos (e.g. ``'ctrl+cmd'``) are valid — *trigger* is
    ``None`` and the hotkey activates when all modifiers are held.
    """
    if pynput_keyboard is None:
        raise RuntimeError("pynput is not installed")

    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("empty hotkey string")

    modifiers: set = set()
    trigger = None

    for part in parts:
        mapped = _MODIFIER_MAP.get(part)
        if mapped:
            key_obj = getattr(pynput_keyboard.Key, mapped, None)
            if key_obj is not None:
                modifiers.add(key_obj)
        else:
            # It's a regular key
            if len(part) == 1:
                trigger = pynput_keyboard.KeyCode.from_char(part)
            else:
                key_obj = getattr(pynput_keyboard.Key, part, None)
                if key_obj is not None:
                    trigger = key_obj
                else:
                    raise ValueError(f"unknown key: {part}")

    if not modifiers and trigger is None:
        raise ValueError("hotkey must contain at least one key")

    return frozenset(modifiers), trigger


# ---------------------------------------------------------------------------
# Stream cleanup
# ---------------------------------------------------------------------------

def _close_stream(stream: Any) -> None:
    """Stop and close a sounddevice InputStream, swallowing errors."""
    if stream is None:
        return
    with portaudio_lock:
        try:
            stream.stop()
        except Exception as exc:
            debug_log(f"stream.stop() failed: {exc}", "dictation")
        try:
            stream.close()
            stream_closed(stream)
        except Exception as exc:
            debug_log(f"stream.close() failed: {exc}", "dictation")


# ---------------------------------------------------------------------------
# Capture for a caller
# ---------------------------------------------------------------------------

class CaptureRefused(Exception):
    """A capture could not start. ``reason`` is ``unavailable`` (no audio backend), ``not_ready``
    (Whisper is not loaded), ``busy`` (a dictation or another capture is open) or ``microphone``
    (the input device could not be opened)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Capture:
    """One capture in progress: its audio, its stream and its length cap."""

    def __init__(self, token: int, stream_rate: int) -> None:
        self.token = token
        self.stream_rate = stream_rate
        self.frames: list = []
        self.stream: Optional[Any] = None
        self.timer: Optional[threading.Timer] = None
        self.closed = False
        self.full = False
        self.started_at = time.time()


# ---------------------------------------------------------------------------
# Main engine
# ---------------------------------------------------------------------------


class DictationEngine:
    """Hold-to-dictate engine.

    Parameters
    ----------
    whisper_model_ref : callable
        ``lambda`` returning the shared Whisper model (or *None* if not ready).
    whisper_backend_ref : callable
        ``lambda`` returning ``"mlx"`` or ``"faster-whisper"``.
    mlx_repo_ref : callable
        ``lambda`` returning the MLX HuggingFace repo string (or *None*).
    hotkey : str
        Hotkey combination, e.g. ``"ctrl+shift+d"``.
    sample_rate : int
        Audio sample rate (should match Whisper expectations, default 16000).
    on_dictation_start : callable | None
        Called when recording starts (for face state, listener pause, etc.).
    on_dictation_processing_start : callable | None
        Called after the user releases the hotkey, once audio has been captured
        and the stop beep has played, just before transcription begins. Used by
        the UI to switch the face into a "processing" state while we transcribe
        and paste.
    on_dictation_end : callable | None
        Called when the full dictation cycle (recording + transcription +
        paste) has finished.
    transcribe_lock : threading.Lock | None
        Lock shared with the voice listener to serialise Whisper calls.
    on_dictation_result : callable | None
        Called with ``(entry_dict)`` after a successful dictation is saved
        to history. Used by the UI to update the history window.
    speech_check : callable | None
        ``(audio, sample_rate) -> bool``: whether the audio holds speech at all.
        Silent audio is never sent to Whisper. Defaults to ``audio_has_speech``.
    """

    def __init__(
        self,
        whisper_model_ref: Callable[[], Any],
        whisper_backend_ref: Callable[[], Optional[str]],
        mlx_repo_ref: Callable[[], Optional[str]],
        hotkey: str = "ctrl+shift+d",
        sample_rate: int = 16000,
        on_dictation_start: Optional[Callable[[], None]] = None,
        on_dictation_processing_start: Optional[Callable[[], None]] = None,
        on_dictation_end: Optional[Callable[[], None]] = None,
        transcribe_lock: Optional[threading.Lock] = None,
        on_dictation_result: Optional[Callable] = None,
        history: Optional[DictationHistory] = None,
        voice_device: Optional[str] = None,
        filler_removal: bool = False,
        custom_dictionary: Optional[list] = None,
        cfg: Any = None,
        thinking: bool = False,
        speech_check: Optional[Callable[[Any, int], bool]] = None,
    ) -> None:
        self._whisper_model_ref = whisper_model_ref
        self._whisper_backend_ref = whisper_backend_ref
        self._mlx_repo_ref = mlx_repo_ref
        self._target_sample_rate = sample_rate  # Whisper expects this rate
        self._stream_sample_rate = sample_rate  # Actual device rate (may differ)
        self._on_dictation_start = on_dictation_start
        self._on_dictation_processing_start = on_dictation_processing_start
        self._on_dictation_end = on_dictation_end
        self._on_dictation_result = on_dictation_result
        self._transcribe_lock = transcribe_lock or threading.Lock()
        self.history = history or DictationHistory()
        self._voice_device = voice_device
        self._filler_removal = filler_removal
        self._custom_dictionary = custom_dictionary or []
        self._cfg = cfg
        self._thinking = thinking
        self._speech_check = speech_check or (
            lambda audio, rate: audio_has_speech(audio, rate, self._setting("voice_min_energy", 0.02)))

        # Parse hotkey
        self._modifiers, self._trigger = parse_hotkey(hotkey)
        self._hotkey_str = hotkey

        # State
        self._recording = False
        self._hands_free = False  # True when in continuous (double-tap) mode
        self._audio_frames: list = []
        self._stream: Optional[Any] = None
        self._listener: Optional[Any] = None
        self._pressed_modifiers: set = set()
        self._record_start_time: float = 0.0
        self._lock = threading.Lock()
        self._started = False
        # Monotonic recording-session token. Each press increments it; the
        # _begin_recording worker only mutates engine state while its token
        # is still current, so a stale worker from a superseded press can
        # never clobber a newer session or leak a live stream.
        self._session = 0
        # Sessions pressed but not yet finished (finalised, abandoned or
        # discarded). The end notice (listener resumed, face idle) fires only
        # when the last open session finishes, so an older dictation that is
        # still transcribing never ends a newer recording. ``_end_owed``
        # remembers an end notice held back for a newer session, so the
        # listener is resumed even if that newer press finishes silently.
        self._open_sessions: set = set()
        self._end_owed = False
        # A capture for a caller (``start_capture``): at most one, and never beside a hotkey recording.
        self._capture: Optional[_Capture] = None

        # Double-tap detection for hands-free mode
        self._last_hotkey_release_time: float = 0.0
        self._double_tap_window: float = 0.4  # seconds

        # Suppress recording activation during clipboard paste (the pynput
        # Controller used for paste sends synthetic key events that the
        # listener would otherwise interpret as a fresh hotkey press).
        self._paste_in_progress = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start listening for the hotkey."""
        if pynput_keyboard is None:
            debug_log("pynput not installed — dictation disabled", "dictation")
            return
        if sd is None:
            debug_log("sounddevice not available — dictation disabled", "dictation")
            return
        if self._started:
            return

        # macOS 26+ enforces that TSM (Text Services Manager) calls happen on
        # the main dispatch queue.  pynput's keyboard Listener runs a CGEventTap
        # on a background thread whose callback triggers TSM input-source
        # queries, violating this assertion and crashing the process (SIGTRAP).
        # Disable pynput on macOS 26+ until an alternative backend is available.
        if sys.platform == "darwin":
            try:
                mac_ver = platform.mac_ver()[0]
                major = int(mac_ver.split(".")[0]) if mac_ver else 0
            except (ValueError, IndexError):
                major = 0
            if major >= 26:
                debug_log(
                    f"pynput disabled on macOS {mac_ver} "
                    "(TSM main-thread assertion)", "dictation",
                )
                print(
                    "  ⚠️  Dictation is not available on macOS 26+ "
                    "(pynput keyboard listener incompatibility)",
                    flush=True,
                )
                return

        self._listener = pynput_keyboard.Listener(
            on_press=self._on_key_press,
            on_release=self._on_key_release,
        )
        self._listener.start()
        self._started = True
        debug_log(f"dictation engine started (hotkey: {self._hotkey_str})", "dictation")

    def stop(self) -> None:
        """Stop the dictation engine and clean up."""
        if self._recording:
            self._stop_recording(discard=True)
        self._cancel_any_capture()
        if self._listener is not None:
            self._listener.stop()
            self._listener = None
        self._started = False
        debug_log("dictation engine stopped", "dictation")

    @property
    def is_recording(self) -> bool:
        return self._recording

    def set_on_dictation_result(self, callback: Optional[Callable]) -> None:
        """Set the callback invoked after a successful dictation."""
        self._on_dictation_result = callback

    # ------------------------------------------------------------------
    # Capture for a caller
    # ------------------------------------------------------------------

    def capture_blocker(self) -> Optional[str]:
        """Why a capture could not start now (``unavailable``, ``not_ready`` or ``busy``), or ``None``."""
        if sd is None or np is None:
            return "unavailable"
        if self._whisper_model_ref() is None and self._whisper_backend_ref() != "mlx":
            return "not_ready"
        with self._lock:
            if self._capture is not None or self._recording or self._open_sessions:
                return "busy"
        return None

    def start_capture(self, max_seconds: float) -> int:
        """Record from the microphone until ``stop_capture`` or ``cancel_capture``; returns the capture's token.

        Used by callers that show the text themselves (the web chat's microphone button). The listener
        is paused and the face shows dictation exactly as for the hotkey, and a hotkey press during the
        capture starts nothing. After ``max_seconds`` the microphone is released and the audio is kept
        for ``stop_capture``. Raises ``CaptureRefused``. Opens the stream on the calling thread, so the
        caller must not be the pynput hook thread.
        """
        reason = self.capture_blocker()
        if reason is not None:
            raise CaptureRefused(reason)
        with self._lock:
            if self._capture is not None or self._recording or self._open_sessions:
                raise CaptureRefused("busy")
            self._session += 1
            token = self._session
            self._open_sessions.add(token)
            capture = _Capture(token, self._target_sample_rate)
            self._capture = capture

        if self._on_dictation_start:
            try:
                self._on_dictation_start()
            except Exception as exc:
                debug_log(f"on_dictation_start callback error: {exc}", "dictation")
        try:
            capture.stream, capture.stream_rate = self._open_capture_stream(capture)
        except Exception as exc:
            debug_log(f"dictation capture could not open the microphone: {type(exc).__name__}", "dictation")
            with self._lock:
                self._capture = None
            self._finish_session(token)
            raise CaptureRefused("microphone")
        with self._lock:
            still_open = self._capture is capture
        if not still_open:
            # The engine was stopped while the stream opened: nothing owns the stream, so release it.
            self._release_capture_stream(capture)
            debug_log("dictation capture ended while the microphone opened", "dictation")
            raise CaptureRefused("unavailable")
        capture.started_at = time.time()
        capture.timer = threading.Timer(max_seconds, self._capture_full, args=(capture,))
        capture.timer.daemon = True
        capture.timer.start()
        _play_beep(_get_start_beep())
        debug_log("dictation capture started", "dictation")
        return token

    def capture_state(self, token: int) -> Optional[str]:
        """``recording``, ``full`` (the length cap was reached), or ``None`` for an unknown capture."""
        with self._lock:
            capture = self._capture
            if capture is None or capture.token != token:
                return None
            return "full" if capture.full else "recording"

    def stop_capture(self, token: int) -> Optional[str]:
        """End the capture and return its transcript (empty when nothing was heard); ``None`` when
        ``token`` is not the open capture. The text is returned to the caller and goes nowhere else."""
        capture = self._take_capture(token)
        if capture is None:
            return None
        text = ""
        try:
            self._release_capture_stream(capture)
            _play_beep(_get_stop_beep())
            duration = time.time() - capture.started_at
            debug_log(f"dictation capture stopped ({duration:.1f}s)", "dictation")
            if self._on_dictation_processing_start and self._is_newest_open(token):
                try:
                    self._on_dictation_processing_start()
                except Exception as exc:
                    debug_log(f"on_dictation_processing_start callback error: {exc}", "dictation")
            text = self._capture_transcript(capture)
        except Exception as exc:
            debug_log(f"dictation capture error: {type(exc).__name__}", "dictation")
        finally:
            self._finish_session(token)
        return text

    def cancel_capture(self, token: int) -> bool:
        """Drop the capture and release the microphone without transcribing. False for an unknown token."""
        capture = self._take_capture(token)
        if capture is None:
            return False
        self._release_capture_stream(capture)
        self._finish_session(token)
        debug_log("dictation capture cancelled", "dictation")
        return True

    def _cancel_any_capture(self) -> None:
        with self._lock:
            capture = self._capture
        if capture is not None:
            self.cancel_capture(capture.token)

    def _take_capture(self, token: int) -> Optional[_Capture]:
        with self._lock:
            capture = self._capture
            if capture is None or capture.token != token:
                return None
            self._capture = None
        if capture.timer is not None:
            capture.timer.cancel()
        return capture

    def _release_capture_stream(self, capture: _Capture) -> None:
        capture.closed = True
        stream, capture.stream = capture.stream, None
        _close_stream(stream)

    def _capture_full(self, capture: _Capture) -> None:
        """The length cap: release the microphone, keep the audio for ``stop_capture``."""
        with self._lock:
            if self._capture is not capture:
                return
            capture.full = True
        self._release_capture_stream(capture)
        debug_log("dictation capture reached its length cap", "dictation")

    def _open_capture_stream(self, capture: _Capture):
        """Open and start an input stream feeding ``capture``; returns ``(stream, rate)``."""
        stream_kwargs = resolve_input_device(sd, self._voice_device)
        try:
            with portaudio_lock:
                if "device" in stream_kwargs:
                    dev_info = sd.query_devices(stream_kwargs["device"])
                else:
                    dev_info = sd.query_devices(kind="input")
            native_rate = int(dev_info.get("default_samplerate", self._target_sample_rate))
        except Exception:
            native_rate = self._target_sample_rate

        def callback(indata, frames, time_info, status) -> None:
            if capture.closed:
                return
            frame = mono_capture(indata).copy()
            capture.frames.append(frame)
            if frame.size:
                rms = math.sqrt(float((frame.astype("float32") ** 2).mean()))
                voice_levels.publish(voice_levels.Voice.MICROPHONE, voice_levels.level_from_rms(rms))

        with _suppress_stderr(), portaudio_lock:
            stream, rate, _channels = open_input_stream(
                sd, native_rate, 100, stream_kwargs,
                callback=callback, log_category='dictation',
                fallback_rate=self._target_sample_rate,
            )
            stream_opened(stream)
        try:
            with portaudio_lock:
                stream.start()
        except Exception:
            _close_stream(stream)
            raise
        return stream, rate

    def _capture_transcript(self, capture: _Capture) -> str:
        """Transcribe a capture's audio and apply the dictionary and filler removal. Never logs the text."""
        if not capture.frames:
            debug_log("dictation capture heard nothing", "dictation")
            return ""
        audio = np.concatenate(capture.frames)
        return self._transcribe_for_caller(audio, capture.stream_rate)

    def _transcribe_for_caller(self, audio, rate: int) -> str:
        """The transcript of mono float32 ``audio`` at ``rate``: resampled to the model's rate, gated, then given
        the custom dictionary and filler removal. Never logs the text."""
        if rate != self._target_sample_rate:
            audio = _resample(audio, rate, self._target_sample_rate)
        if len(audio) < self._target_sample_rate * 0.3:
            debug_log("dictation capture too short for transcription", "dictation")
            return ""
        text = self._transcribe(audio)
        if text and self._custom_dictionary:
            text = _apply_custom_dictionary(text, self._custom_dictionary)
        if text and self._filler_removal:
            text = _llm_clean_dictation(text, self._cfg, thinking=self._thinking, log_text=False)
        return text or ""

    def transcribe_blocker(self) -> Optional[str]:
        """Why audio could not be transcribed now (``unavailable`` or ``not_ready``), or ``None``."""
        if sd is None or np is None:
            return "unavailable"
        if self._whisper_model_ref() is None and self._whisper_backend_ref() != "mlx":
            return "not_ready"
        return None

    def transcribe_samples(self, samples, rate: int) -> str:
        """Transcribe audio recorded elsewhere (mono float32 in -1..1 at ``rate``), for a caller that shows the
        text itself (phone access). Only transcribes: no microphone, listener pause, face change, beep, paste
        or history entry, so it may run beside a capture. Returns ``""`` for audio that is too short, silent or
        when the model is not ready. The audio and the text are never stored or logged."""
        if self.transcribe_blocker() is not None:
            debug_log("dictation cannot transcribe supplied audio now", "dictation")
            return ""
        audio = np.asarray(samples, dtype=np.float32)
        debug_log(f"dictation transcribing supplied audio ({len(audio) / max(1, rate):.1f}s)", "dictation")
        text = self._transcribe_for_caller(audio, int(rate))
        debug_log(f"dictation supplied audio {'gave text' if text else 'gave nothing'}", "dictation")
        return text

    # ------------------------------------------------------------------
    # Key event handlers
    # ------------------------------------------------------------------

    def _normalise_key(self, key) -> Any:
        """Normalise a key event to compare against our parsed trigger/modifiers."""
        # pynput sometimes gives KeyCode with vk but char=None for modified combos
        if hasattr(key, "char") and key.char is not None:
            return pynput_keyboard.KeyCode.from_char(key.char.lower())
        return key

    def _key_matches(self, key, nkey, target) -> bool:
        """Check whether *key* (raw) / *nkey* (normalised) matches *target*."""
        if target is None:
            return False
        if nkey == target or key == target:
            return True
        if getattr(key, "name", None) == getattr(target, "name", None):
            return True
        if hasattr(key, "char") and key.char:
            if pynput_keyboard.KeyCode.from_char(key.char.lower()) == target:
                return True
        return False

    def _all_modifiers_held(self) -> bool:
        """Return True when every required modifier is currently pressed."""
        return all(
            m in self._pressed_modifiers or any(
                getattr(p, "name", None) == getattr(m, "name", None)
                for p in self._pressed_modifiers
            )
            for m in self._modifiers
        )

    def _on_key_press(self, key) -> None:
        nkey = self._normalise_key(key)

        # Escape always stops hands-free recording
        if self._hands_free and self._recording:
            if getattr(key, "name", None) == "esc" or getattr(nkey, "name", None) == "esc":
                debug_log("hands-free stopped via Escape", "dictation")
                self._stop_recording()
                return

        # Track modifiers currently held
        if any(self._key_matches(key, nkey, m) for m in self._modifiers):
            self._pressed_modifiers.add(nkey if nkey in self._modifiers else key)

        # In hands-free mode, hotkey press stops recording
        if self._hands_free and self._recording:
            mods_held = self._all_modifiers_held()
            if self._trigger is not None:
                if mods_held and self._key_matches(key, nkey, self._trigger):
                    debug_log("hands-free stopped via hotkey", "dictation")
                    self._stop_recording()
                    return
            elif mods_held and len(self._pressed_modifiers) >= len(self._modifiers):
                debug_log("hands-free stopped via hotkey", "dictation")
                self._stop_recording()
                return

        # Check activation condition
        if not self._recording and not self._paste_in_progress and self._capture is None:
            mods_held = self._all_modifiers_held()

            if self._trigger is not None:
                trigger_match = self._key_matches(key, nkey, self._trigger)
                if mods_held and trigger_match:
                    self._start_recording()
            else:
                if mods_held and len(self._pressed_modifiers) >= len(self._modifiers):
                    self._start_recording()

    def _on_key_release(self, key) -> None:
        nkey = self._normalise_key(key)

        # Remove from pressed set
        self._pressed_modifiers.discard(nkey)
        self._pressed_modifiers.discard(key)
        for m in list(self._pressed_modifiers):
            if getattr(m, "name", None) == getattr(key, "name", None):
                self._pressed_modifiers.discard(m)

        # In hands-free mode, key release does NOT stop recording
        if self._hands_free:
            return

        # Normal hold-to-dictate: any required key released → stop
        if self._recording:
            trigger_released = self._key_matches(key, nkey, self._trigger)
            modifier_released = any(
                self._key_matches(key, nkey, m) for m in self._modifiers
            )
            if trigger_released or modifier_released:
                # Check for double-tap: if released quickly, transition to hands-free
                now = time.time()
                hold_duration = now - self._record_start_time
                if hold_duration < self._double_tap_window:
                    time_since_last = now - self._last_hotkey_release_time
                    if time_since_last < self._double_tap_window:
                        # Double-tap detected → switch to hands-free
                        self._hands_free = True
                        debug_log("hands-free mode activated (double-tap)", "dictation")
                        self._last_hotkey_release_time = 0.0
                        return
                    # First quick tap — stop recording but remember the time
                    self._last_hotkey_release_time = now
                else:
                    self._last_hotkey_release_time = 0.0
                self._stop_recording()

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    def _start_recording(self) -> None:
        # Flip state only, then hand the heavy work (device query, stream
        # open/start, beep) to a worker thread. This runs on the pynput
        # hook thread: Windows silently unhooks callbacks that take too
        # long, and opening PortAudio streams there raced the listener's
        # audio threads into a native abort (#462).
        with self._lock:
            if self._recording:
                return
            self._recording = True
            self._session += 1
            token = self._session
            self._open_sessions.add(token)

        threading.Thread(
            target=self._begin_recording, args=(token,), daemon=True
        ).start()

    def _abandon_session(self, token: int) -> bool:
        """Roll back a failed session if *token* is still current.

        Returns True when this worker owned the active session (so the
        caller must finish it with ``_finish_session``); False when the
        hotkey was already released, whose stop path finishes the session.
        A hands-free mode armed by this press is dropped with it.
        """
        with self._lock:
            if self._session != token or not self._recording:
                return False
            self._recording = False
            self._hands_free = False
            return True

    def _is_newest_open(self, token: int) -> bool:
        """True when no newer session than *token* is still open."""
        with self._lock:
            return not any(s > token for s in self._open_sessions)

    def _finish_session(self, token: int, *, notify: bool = True) -> None:
        """Close session *token* and fire the end notice if it is due.

        ``notify`` is False for a press that ends silently (it never sent a
        start notice). The notice fires when no other session is still open;
        otherwise it is owed to whichever open session finishes last.
        """
        with self._lock:
            self._open_sessions.discard(token)
            if self._open_sessions:
                if notify:
                    self._end_owed = True
                fire = False
            else:
                fire = notify or self._end_owed
                self._end_owed = False
        if not fire:
            if notify:
                debug_log("dictation end notice held back: another dictation is still open", "dictation")
            return
        if self._on_dictation_end:
            try:
                self._on_dictation_end()
            except Exception as exc:
                debug_log(f"on_dictation_end callback error: {exc}", "dictation")

    def _begin_recording(self, token: int) -> None:
        """Worker: open the audio stream and start capturing."""
        # Check Whisper readiness
        model = self._whisper_model_ref()
        backend = self._whisper_backend_ref()
        if model is None and backend != "mlx":
            debug_log("whisper model not loaded — dictation skipped", "dictation")
            # The "not ready" cue plays here, on this worker, never on the
            # pynput hook thread.
            _play_beep(_get_not_ready_beep())
            if self._abandon_session(token):
                self._finish_session(token, notify=False)
            return

        # Bail early if the press was already released/superseded while the
        # worker was starting up — avoids firing callbacks for a dead press.
        with self._lock:
            if self._session != token or not self._recording:
                return

        debug_log("dictation recording started", "dictation")
        self._audio_frames = []
        self._record_start_time = time.time()

        # Notify listeners (face state, pause main listener)
        if self._on_dictation_start:
            try:
                self._on_dictation_start()
            except Exception as exc:
                debug_log(f"on_dictation_start callback error: {exc}", "dictation")

        # A quick tap can be released while the start notice is on its way, and
        # its session can finish (end notice given) before that start notice
        # lands. The end is then given again, so the listener is resumed; with
        # another dictation still open, that one's finish gives it instead.
        # The notice is given under the engine lock so a newer press cannot
        # start between the check and the notice.
        with self._lock:
            finished = token not in self._open_sessions
            released = finished or not self._recording or self._session != token
            if finished and self._open_sessions:
                self._end_owed = True
            elif finished:
                debug_log("dictation released before it started — listener resumed", "dictation")
                if self._on_dictation_end:
                    try:
                        self._on_dictation_end()
                    except Exception as exc:
                        debug_log(f"on_dictation_end callback error: {exc}", "dictation")
        if released:
            # A press released but not yet finished gets its end notice from its own finish.
            return

        # Play start beep
        _play_beep(_get_start_beep())

        # Prefer the device's native rate for dictation. The capture helper
        # negotiates channel counts and other supported rates on that input.
        try:
            stream_kwargs = resolve_input_device(sd, self._voice_device)
        except Exception as exc:
            print(f'  ❌ Dictation microphone unavailable: {exc}', flush=True)
            debug_log(f'failed to select dictation microphone: {exc}', 'dictation')
            if self._abandon_session(token):
                self._finish_session(token)
            return

        # Query native sample rate
        try:
            with portaudio_lock:
                if "device" in stream_kwargs:
                    dev_info = sd.query_devices(stream_kwargs["device"])
                else:
                    dev_info = sd.query_devices(kind="input")
            native_rate = int(dev_info.get("default_samplerate", self._target_sample_rate))
        except Exception:
            native_rate = self._target_sample_rate

        try:
            with _suppress_stderr(), portaudio_lock:
                stream, self._stream_sample_rate, channels = open_input_stream(
                    sd, native_rate, 100, stream_kwargs,
                    callback=self._audio_callback, log_category='dictation',
                    fallback_rate=self._target_sample_rate,
                )
                stream_opened(stream)
            debug_log(
                f'dictation stream at {self._stream_sample_rate} Hz, {channels} channel(s) '
                f'(resamples to {self._target_sample_rate} Hz)', 'dictation',
            )
        except Exception as exc:
            debug_log(f"failed to open dictation audio stream: {exc}", "dictation")
            if self._abandon_session(token):
                self._finish_session(token)
            return

        try:
            with portaudio_lock:
                stream.start()
        except Exception as exc:
            debug_log(f"failed to start dictation audio stream: {exc}", "dictation")
            _close_stream(stream)
            if self._abandon_session(token):
                self._finish_session(token)
            return

        # The hotkey may have been released (or pressed again, starting a
        # newer session) while the stream was opening on this worker. Only
        # the still-current session may store its stream; anything else is
        # torn down instead of leaking a live microphone capture.
        with self._lock:
            if self._session == token and self._recording:
                self._stream = stream
                stream = None
        if stream is not None:
            debug_log("dictation session superseded before stream opened — closing", "dictation")
            _close_stream(stream)

    def _audio_callback(self, indata, frames, time_info, status) -> None:
        """sounddevice callback — accumulate audio frames."""
        # ``self._recording`` is read without the engine lock.  This is safe
        # because writes happen under the lock in _start_recording and
        # _stop_recording, and a single-word bool read/write is atomic under
        # the GIL.  Worst case is one extra frame captured just after stop
        # or one missed frame just after start — both benign.
        if not self._recording:
            return
        # No max duration cap — the user controls when to stop (release hotkey).
        # A cap would paste prematurely mid-dictation and restart recording.
        frame = mono_capture(indata).copy()
        self._audio_frames.append(frame)
        if frame.size:
            rms = math.sqrt(float((frame.astype("float32") ** 2).mean()))
            voice_levels.publish(voice_levels.Voice.MICROPHONE, voice_levels.level_from_rms(rms))

    def _stop_recording(self, discard: bool = False) -> None:
        # Flip state and snapshot the work queue atomically, under minimal
        # lock scope.  All heavy work (stream teardown, beep, transcribe,
        # paste) then runs off-thread so the pynput hotkey callback can
        # return immediately.  This matters on Windows: low-level keyboard
        # hooks are silently removed by the OS when a callback takes more
        # than ~5 s, which leaves pynput in an inconsistent state and can
        # segfault on the next Controller.press/release issued by the paste
        # thread (issue #184).
        with self._lock:
            if not self._recording:
                return
            self._recording = False
            self._hands_free = False
            stream = self._stream
            self._stream = None
            audio_frames = self._audio_frames
            self._audio_frames = []
            start_time = self._record_start_time
            token = self._session
            if discard:
                # Shutdown ends the dictation cycle outright, whatever older
                # sessions are still transcribing.
                self._open_sessions.clear()
                self._end_owed = False

        if discard:
            # Shutdown path — tear down synchronously so the caller knows
            # everything is finished before the engine is gone.
            _close_stream(stream)
            self._finish_session(token)
            return

        threading.Thread(
            target=self._finalise_and_transcribe,
            args=(stream, audio_frames, start_time, token),
            daemon=True,
        ).start()

    def _finalise_and_transcribe(
        self,
        stream: Any,
        audio_frames: list,
        start_time: float,
        token: int,
    ) -> None:
        """Worker: close stream, play beep, transcribe, paste.

        Runs on a background thread so the pynput hotkey callback returns
        immediately.  See ``_stop_recording`` for the rationale.

        Session *token* is finished in the ``finally`` block, so a failure in
        ``_close_stream`` or ``_play_beep`` still unpauses the voice listener
        and resets the face state, while a newer recording that is still
        open keeps both (see ``_finish_session``).
        """
        try:
            _close_stream(stream)
            _play_beep(_get_stop_beep())

            duration = time.time() - start_time
            debug_log(f"dictation recording stopped ({duration:.1f}s)", "dictation")

            # A newer press that is already recording owns the face: its
            # DICTATING state is not replaced by this session's processing.
            if self._on_dictation_processing_start and self._is_newest_open(token):
                try:
                    self._on_dictation_processing_start()
                except Exception as exc:
                    debug_log(f"on_dictation_processing_start callback error: {exc}", "dictation")

            self._transcribe_and_paste(audio_frames)
        except Exception as exc:
            debug_log(f"dictation finalise error: {exc}", "dictation")
        finally:
            self._finish_session(token)

    # ------------------------------------------------------------------
    # Transcription & paste
    # ------------------------------------------------------------------

    def _transcribe_and_paste(self, frames: list) -> None:
        try:
            if not frames:
                debug_log("no audio frames captured", "dictation")
                return

            audio = np.concatenate(frames)

            # Resample to target rate if stream ran at a different rate
            if self._stream_sample_rate != self._target_sample_rate:
                audio = _resample(audio, self._stream_sample_rate, self._target_sample_rate)

            # Require at least 0.3s of audio
            if len(audio) < self._target_sample_rate * 0.3:
                debug_log("audio too short for transcription", "dictation")
                return

            text = self._transcribe(audio)

            # Apply custom dictionary corrections
            if text and self._custom_dictionary:
                text = _apply_custom_dictionary(text, self._custom_dictionary)

            # LLM-based filler word removal
            if text and self._filler_removal:
                text = _llm_clean_dictation(text, self._cfg, thinking=self._thinking)

            if text:
                duration = len(audio) / self._target_sample_rate
                debug_log(f"dictation result: {text!r}", "dictation")
                self._paste_in_progress = True
                try:
                    _clipboard_paste(text)
                finally:
                    self._paste_in_progress = False
                # Persist to history
                entry = self.history.add(text, duration=duration)
                if self._on_dictation_result:
                    try:
                        self._on_dictation_result(entry)
                    except Exception:
                        pass
            else:
                debug_log("empty transcription — no paste", "dictation")
        except Exception as exc:
            debug_log(f"dictation transcribe/paste error: {exc}", "dictation")

    def _transcribe(self, audio) -> str:
        """Transcribe audio using the shared Whisper model. Silence gives an empty transcript."""
        if not self._speech_check(audio, self._target_sample_rate):
            debug_log("dictation audio is silent, not transcribed", "dictation")
            return ""
        backend = self._whisper_backend_ref()
        model = self._whisper_model_ref()

        with self._transcribe_lock:
            if backend == "mlx":
                return self._transcribe_mlx(audio)
            elif model is not None:
                return self._transcribe_faster_whisper(model, audio)
            else:
                debug_log("no whisper model available", "dictation")
                return ""

    def _transcribe_mlx(self, audio) -> str:
        repo = self._mlx_repo_ref()
        if not repo:
            return ""
        try:
            import mlx_whisper
            result = mlx_whisper.transcribe(audio, path_or_hf_repo=repo, language=None)
            if not isinstance(result, dict):
                return ""
            segments = result.get("segments")
            if not segments:
                return result.get("text", "").strip()
            kept = self._speech_segments(
                (str(seg.get("text", "")), seg.get("no_speech_prob")) for seg in segments)
            return " ".join(text.strip() for text in kept).strip()
        except Exception as exc:
            debug_log(f"MLX transcription error: {exc}", "dictation")
            return ""

    def _transcribe_faster_whisper(self, model, audio) -> str:
        try:
            try:
                segments, _info = model.transcribe(audio, language=None, vad_filter=False)
            except TypeError:
                segments, _info = model.transcribe(audio, language=None)
            kept = self._speech_segments(
                (seg.text, getattr(seg, "no_speech_prob", None)) for seg in segments)
            return " ".join(kept).strip()
        except Exception as exc:
            debug_log(f"faster-whisper transcription error: {exc}", "dictation")
            return ""

    def _setting(self, name: str, default: float) -> float:
        try:
            return float(getattr(self._cfg, name, default))
        except (TypeError, ValueError):
            return default

    def _speech_segments(self, segments) -> list:
        """Drop the segments Whisper itself rates as not speech: the stock phrases it invents for
        silence and room noise. Same no-speech gate as the voice listener. Never logs the text."""
        from ..listening.listener import is_whisper_hallucination

        threshold = self._setting("whisper_no_speech_threshold", 0.5)
        kept, dropped = [], 0
        for text, no_speech_prob in segments:
            if isinstance(no_speech_prob, (int, float)) and is_whisper_hallucination(float(no_speech_prob), threshold):
                dropped += 1
                continue
            kept.append(text)
        if dropped:
            debug_log(f"dictation dropped {dropped} segment(s) Whisper rated as not speech", "dictation")
        return kept
