"""Jarvis saying each setup question aloud, with a voice that runs on this computer.

Speech is a courtesy: a voice that is not here yet, no network or no sound device leaves setup silent,
never slower and never with a dialog. What is said is never logged. See ``setup_wizard.spec.md``.
"""

from contextlib import contextmanager
from pathlib import Path
import sys
import threading
from time import monotonic, sleep

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from desktop_app.voice_panel import PREVIEW_KEYS
from jarvis import config
from jarvis.debug import debug_log
from jarvis.output import voice_preview
from jarvis.output.kokoro import kokoro_files_present
from jarvis.output.piper_voices import PIPER_DEFAULT_VOICE, piper_voice_downloaded
from jarvis.personality import effective, normalise, voice_overrides
from jarvis.voice_levels import level_from_rms

_LOG = "setup"


class Cancelled(BaseException):
    """Unwind a worker even through a downloader or driver that swallows ordinary errors."""


@contextmanager
def audio_stream(factory, check_cancelled, *, deadline=None, **options):
    """A PortAudio stream opened and closed under the shared lock, never after a cancel or deadline."""
    from jarvis.utils.audio_lock import portaudio_lock, stream_closed, stream_opened

    def check_ready():
        check_cancelled()
        if deadline is not None and monotonic() >= deadline:
            raise TimeoutError

    with portaudio_lock:
        check_ready()
        stream = factory(**options)
        stream_opened(stream)
    try:
        with portaudio_lock:
            check_ready()
            stream.start()
        yield stream
    finally:
        with portaudio_lock:
            try:
                stream.close()
            finally:
                stream_closed(stream)


def play_samples(samples, rate, check_cancelled, on_level=None):
    """Play int16 ``samples`` on the default output, reporting loudness, until done or cancelled."""
    import numpy as np
    import sounddevice as sd

    samples = samples.reshape(-1)
    offset = 0

    def output(outdata, frames, *_):
        nonlocal offset
        try:
            check_cancelled()
        except BaseException:
            raise sd.CallbackAbort
        count = min(frames, len(samples) - offset)
        chunk = samples[offset:offset + count]
        outdata[:count, 0] = chunk
        outdata[count:] = 0
        offset += count
        if on_level is not None and count:
            rms = float(np.sqrt(np.mean(chunk.astype("float32") ** 2)))
            on_level(level_from_rms(rms, 32768.0))
        if offset == len(samples):
            raise sd.CallbackStop

    with audio_stream(sd.OutputStream, check_cancelled, samplerate=rate, channels=1,
                      dtype="int16", callback=output) as stream:
        while stream.active:
            check_cancelled()
            sleep(0.03)
    check_cancelled()


class LocalVoice:
    """The configured local voice, built the way the daemon builds it."""

    def ready(self, values) -> bool:
        """Whether speaking now would download nothing."""
        engine = str(values.get("tts_engine") or "piper").lower()
        if engine == "chatterbox":
            return False
        if engine == "kokoro" and not kokoro_files_present():
            return False
        custom = values.get("tts_piper_model_path")
        if custom:
            path = Path(str(custom)).expanduser()
            return path.is_file() and Path(f"{path}.json").is_file()
        # Piper stands in when Kokoro cannot speak, so its voice is needed either way.
        return piper_voice_downloaded(str(values.get("tts_piper_voice") or PIPER_DEFAULT_VOICE))

    def fetch(self, values, check_cancelled):
        """Download what the voice needs; the preview renderer verifies every file."""
        voice_preview.render_preview(values, "Hello.", lambda _message: check_cancelled())

    def render(self, values, text, check_cancelled):
        result = voice_preview.render_preview(values, text, lambda _message: check_cancelled())
        return result.samples, result.sample_rate

    def play(self, samples, rate, check_cancelled, on_level):
        play_samples(samples, rate, check_cancelled, on_level)


def default_engine():
    return LocalVoice()


def screen_reader_active() -> bool:
    """Whether something is already reading the window aloud."""
    try:
        if sys.platform == "win32":
            import ctypes

            flag = ctypes.c_int()
            user32 = ctypes.WinDLL("user32")
            if user32.SystemParametersInfoW(0x0046, 0, ctypes.byref(flag), 0) and flag.value:  # SPI_GETSCREENREADER
                return True
            kernel32 = ctypes.WinDLL("kernel32")
            kernel32.OpenMutexW.restype = ctypes.c_void_p
            handle = kernel32.OpenMutexW(0x00100000, False, "NarratorRunning")  # SYNCHRONIZE
            if handle:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
                return True
            return False
        from PyQt6.QtGui import QAccessible

        return QAccessible.isActive()
    except Exception as exc:
        debug_log(f"screen reader check unavailable ({type(exc).__name__})", _LOG)
        return False


def configured_voice_values(settings) -> dict:
    """The voice Jarvis would speak with under ``settings``, including the personality's own."""
    defaults = config.get_default_config()
    custom = settings.get("personality_custom_text")
    style, _ = effective(normalise(settings.get("personality")), custom if isinstance(custom, str) else "")
    values = {key: settings.get(key, defaults[key]) for key in PREVIEW_KEYS}
    values.update(voice_overrides(settings.get("personality_voices"), style, defaults))
    return values


class SetupVoice(QObject):
    """One line at a time, off the GUI thread.

    Worker threads never touch Qt: a timer on the GUI thread watches them and reports changes.
    """

    changed = pyqtSignal()

    def __init__(self, level, *, muted=False, parent=None):
        super().__init__(parent)
        self.muted = muted
        self._engine = default_engine()
        self._level = level
        self._held = False
        self._closed = threading.Event()
        self._cancel = threading.Event()
        self._speaking = threading.Event()
        self._output = threading.Lock()
        self._render = threading.Lock()
        self._fetched = set()
        self._thread = None
        self._reported = False
        self._poll = QTimer(self)
        self._poll.setInterval(40)
        self._poll.timeout.connect(self._report)

    def is_speaking(self) -> bool:
        return self._speaking.is_set() and not self._cancel.is_set()

    def say(self, text, values):
        self.stop()
        if self.muted or self._held or self._closed.is_set() or not text:
            return
        self._cancel = threading.Event()
        self._speaking = threading.Event()
        self._thread = threading.Thread(
            target=self._speak, args=(text, dict(values), self._cancel, self._speaking), daemon=True,
        )
        self._thread.start()
        self._poll.start()

    def stop(self):
        self._cancel.set()
        self._report()

    def set_muted(self, muted):
        self.muted = muted
        if muted:
            self.stop()

    def hold(self):
        """Stay quiet, whatever is asked, until ``release``."""
        self._held = True
        self.stop()

    def release(self):
        self._held = False

    def shutdown(self):
        self._closed.set()
        self.stop()
        self._poll.stop()

    def wait_until_quiet(self, check_cancelled):
        """Block a worker thread until nothing is coming out of the speakers."""
        while not self._output.acquire(timeout=0.05):
            check_cancelled()
        self._output.release()

    def _report(self):
        speaking = self.is_speaking()
        if speaking != self._reported:
            self._reported = speaking
            self.changed.emit()
        if not speaking and (self._thread is None or not self._thread.is_alive()):
            self._poll.stop()

    def _speak(self, text, values, cancel, speaking):
        def check():
            if cancel.is_set() or self._closed.is_set():
                raise Cancelled

        try:
            if not self._engine.ready(values):
                self._fetch(values)
                return
            with self._render:
                check()
                samples, rate = self._engine.render(values, text, check)
            with self._output:
                check()
                speaking.set()
                self._engine.play(samples, rate, check, self._level)
        except Cancelled:
            pass
        except Exception as exc:
            debug_log(f"setup voice unavailable ({type(exc).__name__})", _LOG)
        finally:
            speaking.clear()

    def _fetch(self, values):
        """Get a missing voice once, quietly; it speaks from the next page after it arrives."""
        voice = tuple(str(values.get(key)) for key in
                      ("tts_engine", "tts_piper_voice", "tts_kokoro_voice", "tts_piper_model_path"))
        if voice in self._fetched:
            return
        self._fetched.add(voice)

        def check():
            if self._closed.is_set():
                raise Cancelled

        def fetch():
            try:
                self._engine.fetch(values, check)
                debug_log("setup voice downloaded", _LOG)
            except Cancelled:
                pass
            except Exception as exc:
                debug_log(f"setup voice download failed ({type(exc).__name__})", _LOG)

        threading.Thread(target=fetch, daemon=True).start()
