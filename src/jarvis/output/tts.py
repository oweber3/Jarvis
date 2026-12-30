from __future__ import annotations

import os
import re
import sys
import tempfile
import threading
import time
import warnings
from collections import deque
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator, Optional, Sequence, Tuple
from urllib.parse import urlparse

from ..assistant_state import AssistantState, set_state
from .. import voice_levels
from ..debug import debug_log
from ..desktop_events import DesktopEvent, emit as emit_desktop_event
from ..utils.audio_lock import portaudio_lock, refresh_audio_devices, stream_closed, stream_opened
from . import kokoro
from .model_download import download_verified
from .piper_voices import PIPER_DEFAULT_VOICE, piper_models_dir, piper_voice_path

if TYPE_CHECKING:
    from ..extensions.api import VoiceOutput, VoiceSink


# ============================================================================
# Piper voice files (output/tts.spec.md, Voice files)
# ============================================================================


def _get_piper_models_dir() -> Path:
    """Get the directory for storing Piper voice models."""
    return piper_models_dir()


def _get_default_piper_model_path() -> str:
    """Get the path to the default Piper voice model."""
    return str(_get_piper_models_dir() / f"{PIPER_DEFAULT_VOICE}.onnx")


def _download_piper_voice(voice_name: str, progress_callback: Optional[Callable[[str], None]] = None) -> Optional[str]:
    """Download a catalogued Piper voice, verified against the pinned catalogue.

    Args:
        voice_name: Voice name like "en_US-lessac-medium"
        progress_callback: Optional callback for progress messages

    Returns:
        Path to the downloaded model, or None if the voice is not catalogued or the download failed
    """
    from . import piper_voices

    voice = piper_voices.piper_voice(voice_name)
    if voice is None:
        if progress_callback:
            progress_callback(f"  ❌ {voice_name} is not in Jarvis's Piper voice catalogue, so it is not downloaded")
            progress_callback("     Place the .onnx and .onnx.json files yourself and choose them as a custom voice file")
        debug_log("Piper voice not in the catalogue; nothing downloaded", "tts")
        return None

    models_dir = _get_piper_models_dir()
    for f in voice.files:
        desc = "model" if f.name.endswith(".onnx") else "config"
        if not download_verified(f.url, models_dir / f.name, size=f.size, digest=f.md5, algorithm="md5",
                                 label=f"Piper {desc}", progress=progress_callback):
            return None
    return str(models_dir / f"{voice_name}.onnx")


def _extract_domain_description(url: str) -> tuple[str, bool]:
    """
    Extract a readable domain description from a URL.

    Returns:
        Tuple of (domain_description, is_homepage)
        - domain_description: e.g., "google.com"
        - is_homepage: True if URL points to homepage (no meaningful path)
    """
    try:
        parsed = urlparse(url)
        domain = parsed.netloc or parsed.path.split('/')[0]

        # Remove common prefixes
        if domain.startswith('www.'):
            domain = domain[4:]

        # Check if it's a homepage (no path or just /)
        path = parsed.path.rstrip('/')
        is_homepage = not path or path == ''

        return domain, is_homepage
    except Exception:
        return url, True


_NUMBERED_MARKER_RE = re.compile(r"^\s*(\d+)[.)]\s+")


def _strip_markdown_for_speech(text: str) -> str:
    """Strip markdown formatting so TTS doesn't read syntax characters aloud.

    Small models often produce markdown (``**bold**``, bullet lists, headings)
    even when told to be conversational. Piper and similar engines read the
    syntax characters literally ("asterisk asterisk bold asterisk asterisk").
    This function removes the markup while preserving the words inside it.

    Handled:
    - Fenced code blocks ``` ```lang\\ncode\\n``` ``` → inner text only
    - Inline code ``` `x` ``` → ``x``
    - Bold ``**x**`` / ``__x__`` → ``x``
    - Italic ``*x*`` / ``_x_`` → ``x``
    - Strikethrough ``~~x~~`` → ``x``
    - Word-internal underscores (e.g. ``my_function``) are preserved so
      identifiers aren't mangled into concatenated words.
    - HTML tags ``<b>x</b>`` → ``x``
    - Leading heading markers ``# ``, ``## `` … at line start → removed
    - Setext heading underlines (``===`` / ``---`` beneath a title line) → removed
    - Leading blockquote markers ``> `` at line start → removed
    - Leading bullet markers ``- ``, ``* ``, ``+ `` at line start → removed
    - Leading numbered-list markers ``1. ``, ``2) ``: stripped only when the
      line is part of a real list — detected as ≥2 adjacent lines whose
      numbers are each ≤ 99. Prevents eating prose like "2024. The year...".
    """
    if not text:
        return text

    # Fenced code blocks: keep inner content, drop fences and language tag.
    text = re.sub(r"```[a-zA-Z0-9_-]*\n?([\s\S]*?)```", r"\1", text)

    # Inline code: keep inner content.
    text = re.sub(r"`([^`]+)`", r"\1", text)

    # Bold / strikethrough (before italic so the double-char form matches first).
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"~~([^~]+)~~", r"\1", text)

    # Italic with asterisk: single * not flanked by another *.
    text = re.sub(r"(?<!\*)\*([^*\s][^*]*?)\*(?!\*)", r"\1", text)
    # Italic with underscore: require word boundaries so we don't eat
    # underscores inside identifiers like "some_variable_name".
    text = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"\1", text)

    # HTML tags: drop tags, keep inner text. Safe here because TTS input is
    # assistant prose, not code discussing literal inequalities like "x<3".
    text = re.sub(r"<[^>]+>", "", text)

    # True list detection: a numbered line is a list item only if it's part
    # of a contiguous group of ≥2 such lines whose numbers are each ≤ 99.
    # This preserves prose like "2024. The year..." and "2023.\n2024." pairs
    # that are clearly years, not list markers.
    lines = text.split("\n")
    numbers = [
        int(m.group(1)) if (m := _NUMBERED_MARKER_RE.match(line)) else None
        for line in lines
    ]
    strip_numbered = [False] * len(lines)
    run_start: Optional[int] = None
    for i in range(len(lines) + 1):
        in_run = i < len(lines) and numbers[i] is not None and numbers[i] <= 99
        if in_run and run_start is None:
            run_start = i
        elif not in_run and run_start is not None:
            if i - run_start >= 2:
                for k in range(run_start, i):
                    strip_numbered[k] = True
            run_start = None

    cleaned: list[str] = []
    for i, line in enumerate(lines):
        # Setext heading underline: a line of only = or - (≥3 chars) directly
        # beneath a non-empty title line. Drop the underline; keep the title.
        if (
            i > 0
            and lines[i - 1].strip()
            and re.fullmatch(r"\s*(=+|-+)\s*", line)
            and len(line.strip()) >= 3
        ):
            continue
        stripped = re.sub(r"^\s*#{1,6}\s+", "", line)        # headings
        stripped = re.sub(r"^\s*>\s?", "", stripped)         # blockquotes
        stripped = re.sub(r"^\s*[-*+]\s+", "", stripped)     # bullets
        if strip_numbered[i]:
            stripped = _NUMBERED_MARKER_RE.sub("", stripped)
        cleaned.append(stripped)
    return "\n".join(cleaned)


def _preprocess_for_speech(text: str) -> str:
    """
    Preprocess text for TTS by converting links to readable descriptions and
    stripping markdown formatting.

    Handles:
    - Markdown links: [text](url) → "Link to domain.com with the text 'text'" or
      "Link to a page under domain.com with the text 'text'"
    - Raw URLs: https://domain.com → "domain.com homepage" or
      https://domain.com/path → "a page under domain.com"
    - Markdown formatting (bold, italic, code, headings, lists) → stripped so
      TTS engines don't read syntax characters (``**``, ``#``, ``-``) aloud.
    """
    # Pattern for markdown links: [text](url)
    markdown_link_pattern = r'\[([^\]]+)\]\(([^)]+)\)'

    def replace_markdown_link(match: re.Match) -> str:
        link_text = match.group(1)
        url = match.group(2)
        domain, is_homepage = _extract_domain_description(url)

        if is_homepage:
            return f"Link to {domain} homepage with the text '{link_text}'"
        else:
            return f"Link to a page under {domain} with the text '{link_text}'"

    # Replace markdown links first
    result = re.sub(markdown_link_pattern, replace_markdown_link, text)

    # Pattern for raw URLs (not already processed as markdown)
    # Matches http://, https://, and www. prefixed URLs
    raw_url_pattern = r'(?<!\()(https?://[^\s<>\[\]()]+|www\.[^\s<>\[\]()]+)(?!\))'

    def replace_raw_url(match: re.Match) -> str:
        url = match.group(1)
        # Ensure URL has protocol for parsing
        if url.startswith('www.'):
            url = 'https://' + url
        domain, is_homepage = _extract_domain_description(url)

        if is_homepage:
            return f"{domain} homepage"
        else:
            return f"a page under {domain}"

    # Replace raw URLs
    result = re.sub(raw_url_pattern, replace_raw_url, result)

    # Strip any remaining markdown so TTS doesn't read syntax aloud.
    result = _strip_markdown_for_speech(result)

    return result


class Utterance:
    """One FIFO entry. The producer owns append/finish and either side can cancel."""

    def __init__(self, engine: _QueuedTTS, completion_callback: Optional[Callable[[], None]],
                 duration_callback: Optional[Callable[[float], None]],
                 first_audio_callback: Optional[Callable[[], None]],
                 failure_callback: Optional[Callable[[bool], None]] = None,
                 request: Optional[threading.Event] = None) -> None:
        self._engine = engine
        self._request = request
        self._failure = failure_callback
        self._completion = completion_callback
        self._duration = duration_callback
        self._first_audio = first_audio_callback
        self._sentences: deque[str] = deque()
        self._finished = False
        self._done = False
        self._played_out = False  # the device took the last sample of the last sentence
        self._cancelled = threading.Event()
        self._spoken: list[str] = []
        self._heard_at: list[float] = []
        self._audio: Optional[_StreamedAudio] = None

    @property
    def spoken_text(self) -> str:
        """Preprocessed sentences whose playback has begun, also available after cancellation."""
        return " ".join(self._spoken)

    @property
    def timeline(self) -> list[tuple[float, str]]:
        """When each sentence began to play (wall time) and its text, for locating an echo in the reply."""
        return list(zip(self._heard_at, self._spoken))

    @property
    def interrupted(self) -> bool:
        """Whether the reply was cancelled before it had played to its end."""
        return self._cancelled.is_set()

    def append(self, sentence: str) -> None:
        """Add one sentence without waiting for synthesis or playback."""
        if self._finished or not sentence.strip():
            return
        text = _preprocess_for_speech(sentence).strip()
        with self._engine._ready:
            if text and not self._finished:
                self._sentences.append(text)
                self._engine._ready.notify()

    def finish(self) -> None:
        """Seal the input. Playback continues until the last sample drains."""
        with self._engine._ready:
            self._finished = True
            self._engine._ready.notify()

    def cancel(self) -> None:
        """Discard this reply alone, including speech already buffered for playback."""
        with self._engine._ready:
            if self._done or self._cancelled.is_set():
                return
            self._cancel()
            if self._engine._active is not self:
                self._engine._queue.remove(self)
        audio = self._audio
        if audio is not None:
            audio.abort()
        debug_log("TTS utterance cancelled", "tts")

    def _cancel(self) -> None:
        # Called under the queue condition. This signal is never recycled for another reply.
        self._cancelled.set()
        self._finished = True
        self._sentences.clear()
        self._engine._ready.notify()

    def _sentences_to_speak(self) -> Iterator[str]:
        while True:
            with self._engine._ready:
                self._engine._ready.wait_for(lambda: self._sentences or self._finished)
                if not self._sentences:
                    return
                text = self._sentences.popleft()
            yield text

    def _heard(self, text: str) -> None:
        self._heard_at.append(time.time())
        self._spoken.append(text)
        self._engine._last_spoken = self._spoken

    def _started(self) -> None:
        callback, self._first_audio = self._first_audio, None
        self._notify(callback)

    def _notify(self, callback, *args) -> None:
        if callback is not None and not self._cancelled.is_set():
            try:
                callback(*args)
            except Exception as exc:
                debug_log(f"TTS callback failed ({type(exc).__name__})", "tts")


class _QueuedTTS:
    """One speaking thread per engine. Queue membership and cancellation share one condition."""

    reports_playback_failure = True
    speaks_sentences = True  # a reply can be supplied through ``open_utterance`` while it is still written

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self._ready = threading.Condition()
        self._queue: deque[Utterance] = deque()
        self._active: Optional[Utterance] = None
        self._last_spoken: list[str] = []
        self._thread: Optional[threading.Thread] = None
        self._start_lock = threading.Lock()
        self._starting = False
        self._stopping = False

    def start(self) -> None:
        self._start()

    def _start(self, reply: Optional[Utterance] = None) -> None:
        if not self.enabled or self._thread is not None:
            return
        with self._start_lock:
            with self._ready:
                if self._thread is not None or self._stopping or (reply and reply._cancelled.is_set()):
                    return
                self._starting = True
            try:
                self._prepare()
                with self._ready:
                    if not self._stopping:
                        worker = threading.Thread(target=self._run, name="tts", daemon=True)
                        worker.start()
                        self._thread = worker
            finally:
                with self._ready:
                    self._starting = False
                    if self._thread is None:
                        self._stopping = False

    def open_utterance(self, completion_callback: Optional[Callable[[], None]] = None,
                       duration_callback: Optional[Callable[[float], None]] = None,
                       first_audio_callback: Optional[Callable[[], None]] = None,
                       *, cancel: Optional[threading.Event] = None,
                       failure_callback: Optional[Callable[[bool], None]] = None) -> Utterance:
        reply = Utterance(self, completion_callback, duration_callback, first_audio_callback, failure_callback, cancel)
        with self._ready:
            if not self.enabled or self._stopping or (cancel is not None and cancel.is_set()):
                reply._cancel()
                return reply
            # Register before a potentially slow voice load so an interrupt reaches this reply too.
            self._queue.append(reply)
        try:
            self._start(reply)
        except BaseException:
            reply.cancel()
            raise
        return reply

    def speak(self, text: str, completion_callback: Optional[Callable[[], None]] = None,
              duration_callback: Optional[Callable[[float], None]] = None,
              first_audio_callback: Optional[Callable[[], None]] = None,
              *, cancel: Optional[threading.Event] = None,
              failure_callback: Optional[Callable[[bool], None]] = None) -> None:
        if self.enabled and text.strip():
            reply = self.open_utterance(completion_callback, duration_callback, first_audio_callback, cancel=cancel,
                                        failure_callback=failure_callback)
            try:
                reply.append(text)
            finally:
                reply.finish()

    def cancel_request(self, request: threading.Event) -> None:
        """Retire one expired request without interrupting other audible or queued replies."""
        with self._ready:
            entries = [self._active, *self._queue]
        for entry in entries:
            if entry is not None and entry._request is request:
                entry.cancel()

    def interrupt(self) -> None:
        """Cancel the active reply and all replies already waiting behind it."""
        self._interrupt(shutdown=False)

    def stop(self) -> None:
        """Wake a waiting consumer. A slow synthesiser retains its worker until it returns."""
        worker = self._interrupt(shutdown=True)
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)

    def _interrupt(self, shutdown: bool) -> Optional[threading.Thread]:
        with self._ready:
            worker = self._thread
            if shutdown and (worker is not None or self._starting):
                self._stopping = True
            for reply in self._queue:
                reply._cancel()
            self._queue.clear()
            active = self._active
            if active is not None:
                active._cancel()
            self._ready.notify()
        audio = active._audio if active is not None else None
        if audio is not None:
            audio.abort()
        debug_log("TTS stopped" if shutdown else "TTS interrupted", "tts")
        return worker

    def _run(self) -> None:
        while True:
            with self._ready:
                self._ready.wait_for(lambda: self._stopping or (
                    self._queue and (self._queue[0]._sentences or self._queue[0]._finished)))
                if self._stopping:
                    self._thread = None
                    self._stopping = False
                    return
                reply = self._queue.popleft()
                if reply._sentences:
                    self._active = reply
                else:
                    reply._done = True
            failed = False
            try:
                if reply._sentences and not reply._cancelled.is_set():
                    set_state(AssistantState.SPEAKING)
                    self._speak_once(reply)
                    failed = not (reply.spoken_text and reply._played_out)
            except Exception as exc:
                failed = True
                debug_log(f"TTS playback failed ({type(exc).__name__})", "tts")
            finally:
                with self._ready:
                    self._active = None
                    reply._done = reply._finished = True
                    reply._sentences.clear()
                # Completion can enqueue speech or stop the engine, so never call it under the lock.
                if failed and reply._failure:
                    reply._notify(reply._failure, bool(reply.spoken_text))
                else:
                    reply._notify(reply._completion)
                del reply

    def is_speaking(self) -> bool:
        return self._active is not None

    @property
    def ready(self) -> bool:
        """The voice is loaded, so opening an utterance does not wait for it."""
        return self.enabled and self._thread is not None

    def get_last_spoken_text(self) -> str:
        return " ".join(self._last_spoken)


class ChatterboxTTS(_QueuedTTS):
    """Experimental TTS implementation using Resemble AI's Chatterbox model."""

    def __init__(self, enabled: bool = True, voice: Optional[str] = None, rate: Optional[int] = None,
                 device: str = "cuda", audio_prompt_path: Optional[str] = None,
                 exaggeration: float = 0.5, cfg_weight: float = 0.5,
                 pc_speakers_enabled: bool = True) -> None:
        super().__init__(enabled)
        self.voice = voice  # Not used in Chatterbox, kept for interface compatibility
        self.rate = rate    # Not directly supported in Chatterbox, kept for interface compatibility
        self.device = device
        self.audio_prompt_path = audio_prompt_path
        self.exaggeration = exaggeration
        self.cfg_weight = cfg_weight
        self.pc_speakers_enabled = pc_speakers_enabled  # off plays muted, keeping the reply's timing

        self._model = None
        self._model_error = None
        self._initialized = False

    def _initialize_with_logging(self) -> None:
        """Initialize Chatterbox with proper logging."""
        import sys

        print("🔧 [TTS] Initializing Chatterbox neural voice synthesis...", file=sys.stderr)

        try:
            print("📦 [TTS] Loading Chatterbox dependencies...", file=sys.stderr)

            # Import dependencies
            import torch
            import torchaudio as ta
            from chatterbox.tts import ChatterboxTTS as ChatterboxModel

            # Check device availability
            if self.device == "cuda" and not torch.cuda.is_available():
                print("⚠️  [TTS] CUDA requested but not available, falling back to CPU", file=sys.stderr)
                actual_device = "cpu"
            else:
                actual_device = self.device

            print(f"🚀 [TTS] Loading Chatterbox model on {actual_device.upper()}...", file=sys.stderr)

            # Load model with proper device specification
            emit_desktop_event(DesktopEvent.CHATTERBOX_PREPARING)
            self._model = ChatterboxModel.from_pretrained(device=actual_device)
            emit_desktop_event(DesktopEvent.CHATTERBOX_READY)

            print("✅ [TTS] Chatterbox neural voice synthesis ready!", file=sys.stderr)

        except ImportError as e:
            emit_desktop_event(DesktopEvent.CHATTERBOX_UNAVAILABLE)
            self._model_error = f"Chatterbox dependencies not available: {e}"
            print(f"❌ [TTS] Missing dependencies: {self._model_error}", file=sys.stderr)
            warnings.warn(f"ChatterboxTTS initialization failed: {self._model_error}")
        except Exception as e:
            emit_desktop_event(DesktopEvent.CHATTERBOX_UNAVAILABLE)
            self._model_error = f"Failed to load Chatterbox model: {e}"
            print(f"❌ [TTS] Model loading failed: {self._model_error}", file=sys.stderr)
            warnings.warn(f"ChatterboxTTS initialization failed: {self._model_error}")

    def _prepare(self) -> None:
        if not self._initialized:
            self._initialize_with_logging()
            self._initialized = True

    def _speak_once(self, reply: Utterance) -> None:
        if self._model is None:
            warnings.warn("Chatterbox TTS not available, skipping speech synthesis")
            return

        import pygame
        import torchaudio as ta

        duration = 0.0
        for text in reply._sentences_to_speak():
            if reply._cancelled.is_set():
                return
            wav = self._model.generate(
                text, audio_prompt_path=self.audio_prompt_path,
                exaggeration=self.exaggeration, cfg_weight=self.cfg_weight,
            )
            if reply._cancelled.is_set():
                return
            if not wav.shape[-1]:
                continue
            duration += wav.shape[-1] / self._model.sr
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_file:
                tmp_path = tmp_file.name
            try:
                ta.save(tmp_path, wav, self._model.sr)
                if reply._cancelled.is_set():
                    return
                pygame.mixer.init(frequency=self._model.sr, size=-16, channels=1, buffer=1024)
                pygame.mixer.music.load(tmp_path)
                if not self.pc_speakers_enabled:
                    pygame.mixer.music.set_volume(0.0)
                with self._ready:
                    if reply._cancelled.is_set():
                        return
                    pygame.mixer.music.play()
                    if self.pc_speakers_enabled:
                        reply._heard(text)
                reply._started()
                while pygame.mixer.music.get_busy():
                    if reply._cancelled.wait(0.05):
                        pygame.mixer.music.stop()
                        return
            finally:
                try:
                    pygame.mixer.quit()
                finally:
                    os.unlink(tmp_path)
        reply._played_out = True
        if duration:
            reply._notify(reply._duration, duration)


class _StreamedAudio:
    """Synthesised chunks handed from the TTS thread to the audio callback.

    Playback starts with the first sentence while later sentences are still
    being synthesised. An underrun plays silence until the next chunk arrives;
    playback ends once synthesis has finished and every sample was played.

    With a voice output's sink (``extensions/extensions.spec.md``), every chunk
    also carries the output's audio. Each block releases to the sink the output
    audio matching the samples the PC side has taken so far, ``lead_in``
    included: the PC plays ``lead_in`` samples of silence first, so the output
    runs that far ahead, and after an underrun it catches up at once. Both share
    the duck gain, applied to the output's audio by its ``scale``. The callback
    only queues bytes in the sink; the sink's own thread does the sending.
    """

    def __init__(self, output: Optional["VoiceSink"] = None,
                 scale: Optional[Callable] = None, audible: bool = True,
                 reply: Optional[Utterance] = None) -> None:
        self._lock = threading.Lock()
        self._aborted = False
        self._reply = reply
        self._markers: deque[tuple[int, str]] = deque()
        self.samples = 0
        self.stream = None
        self._chunks: deque = deque()
        self._offset = 0
        self._finished = False
        self._gain = 1.0  # level reached at the end of the last block
        self._target_gain = 1.0
        self._audible = audible  # False plays zeros on the PC, keeping its timing
        self._taken = 0  # PC samples taken from the chunks, lead-in included
        self._out = output
        self._scale = scale
        self._out_chunks: deque = deque()  # (PC samples, output audio) per chunk
        self._out_offset = 0  # PC samples of the first output chunk already released
        self._out_released = 0
        self._out_error: Optional[str] = None
        self.output_drained = threading.Event()  # every output byte released after synthesis finished
        self._lead_in = 0

    def add_lead(self, lead_in: int) -> None:
        """Delay the PC voice once the first chunk establishes the playback rate."""
        self._lead_in = lead_in
        if lead_in > 0:
            import numpy as np

            self._chunks.append(np.zeros(int(lead_in), dtype=np.int16))

    @property
    def has_output(self) -> bool:
        return self._out is not None

    def set_gain(self, gain: float) -> None:
        """Fade towards ``gain`` over the next block (ducking and restoring)."""
        self._target_gain = max(0.0, min(1.0, float(gain)))

    def append(self, samples, output_pcm: Optional[bytes] = None, text: str = "") -> None:
        """Queue one chunk; with an output sink, ``output_pcm`` is its audio (None stops the output)."""
        with self._lock:
            if text:
                self._markers.append((self.samples, text))
            self.samples += len(samples)
            self._chunks.append(samples)
            if self._out is not None and self._out_error is None:
                if output_pcm is None:
                    self._out_error = "no output audio for a chunk"
                else:
                    self._out_chunks.append((len(samples), output_pcm))

    def finish(self) -> None:
        with self._lock:
            self._finished = True

    def abort(self) -> None:
        """Interrupt only this utterance's devices, even if another has already started."""
        self.close_output(abort=True)
        if self.stream is None:
            return
        with portaudio_lock:
            if self.stream is not None and not self._aborted:
                self._aborted = True
                try:
                    self.stream.abort()
                except Exception as exc:
                    debug_log(f"TTS stream abort failed ({type(exc).__name__})", "tts")

    def close_output(self, abort: bool) -> None:
        """End (or abort) the voice output once; the callback releases nothing after this."""
        with self._lock:
            sink, self._out = self._out, None
            error = self._out_error
        if sink is None:
            return
        if error is not None:
            debug_log(f"Piper TTS voice output stopped: {error}", "tts")
        try:
            if abort or error is not None:
                sink.abort()
                debug_log("Piper TTS voice output aborted", "tts")
            else:
                sink.end()
                debug_log("Piper TTS voice output ended", "tts")
        except Exception as e:
            debug_log(f"Piper TTS voice output close failed: {type(e).__name__}", "tts")

    def fill(self, out) -> bool:
        """Copy the next samples into ``out``; False once all audio has been played."""
        wanted = len(out)
        written = 0
        drained = False
        with self._lock:
            while written < wanted and self._chunks:
                chunk = self._chunks[0]
                take = min(wanted - written, len(chunk) - self._offset)
                out[written:written + take] = chunk[self._offset:self._offset + take]
                written += take
                self._offset += take
                if self._offset >= len(chunk):
                    self._chunks.popleft()
                    self._offset = 0
            self._taken += written
            exhausted = self._finished and not self._chunks
            if exhausted and self._reply is not None:
                self._reply._played_out = True
            target = self._target_gain
            start = self._gain
            self._gain = target
            if self._out is not None and self._out_error is None:
                self._release_output(start, target)
                drained = self._finished and not self._out_chunks
            # A sentence counts for echo only once an audible output reaches its first sample.
            heard = self._taken - self._lead_in if self._audible else 0
            if self._out is not None and self._out_error is None:
                heard = max(heard, self._out_released)
            while self._markers and self._markers[0][0] < heard:
                _, text = self._markers.popleft()
                self._reply._heard(text)
        if drained:
            self.output_drained.set()
        out[written:] = 0
        import numpy as np

        if start != 1.0 or target != 1.0:
            ramp = np.linspace(start, target, wanted + 1, dtype=np.float32)[1:]
            out[:] = np.clip(out * ramp, -32768, 32767).astype(out.dtype)
        # The orb follows the voice even when the PC speakers are off and another output plays it.
        rms = float(np.sqrt(np.mean(np.square(out, dtype=np.float32)))) if wanted else 0.0
        voice_levels.publish(voice_levels.Voice.JARVIS, voice_levels.level_from_rms(rms, full_scale=32768.0))
        if not self._audible:
            out[:] = 0
        return not exhausted

    def _release_output(self, start_gain: float, end_gain: float) -> None:
        """Queue in the sink the output audio up to the PC's position (called with the lock held)."""
        due = self._taken - self._out_released
        parts = []
        while due > 0 and self._out_chunks:
            length, pcm = self._out_chunks[0]
            take = min(due, length - self._out_offset)
            begin = self._out_offset * len(pcm) // length
            self._out_offset += take
            done = self._out_offset >= length
            end = len(pcm) if done else self._out_offset * len(pcm) // length
            parts.append(pcm[begin:end])
            due -= take
            self._out_released += take
            if done:
                self._out_chunks.popleft()
                self._out_offset = 0
        pcm = b"".join(parts)
        if not pcm:
            return
        try:
            if start_gain != 1.0 or end_gain != 1.0:
                import numpy as np

                pcm = self._scale(pcm, np.linspace(start_gain, end_gain, len(pcm) + 1, dtype=np.float32)[1:])
            self._out.write(pcm)
        except Exception as e:
            self._out_error = f"write failed ({type(e).__name__})"


class PiperTTS(_QueuedTTS):
    """TTS implementation using Piper (local neural TTS with exact duration).

    Piper generates actual audio samples, enabling precise duration calculation
    instead of WPM-based estimation. Uses sounddevice for streaming playback
    with responsive interruption support.

    The voice goes to this PC's output device and to the first extra voice
    output that is enabled and opens (``extensions/extensions.spec.md``, Voice
    outputs). The PC switch, each output's switch and its lead are read at the
    start of every reply.
    """

    def __init__(
        self,
        enabled: bool = True,
        voice: Optional[str] = None,
        rate: Optional[int] = None,
        model_path: Optional[str] = None,
        speaker: Optional[int] = None,
        length_scale: float = 1.0,
        noise_scale: float = 0.667,
        noise_w: float = 0.8,
        sentence_silence: float = 0.2,
        pc_speakers_enabled: bool = True,
        voice_outputs: Sequence["VoiceOutput"] = (),
    ) -> None:
        super().__init__(enabled)
        self.voice = voice  # Not used in Piper, kept for interface compatibility
        self.rate = rate    # Not directly supported, use length_scale instead
        self.model_path = model_path
        self.speaker = speaker
        self.length_scale = length_scale
        self.noise_scale = noise_scale
        self.noise_w = noise_w
        self.sentence_silence = sentence_silence
        self.pc_speakers_enabled = pc_speakers_enabled
        self.voice_outputs = list(voice_outputs)

        self._duck_gain = 1.0  # persists across sentences within an utterance

        # Piper voice (lazy loaded)
        self._voice = None
        self._sample_rate: int = 22050  # Piper default, updated on model load
        self._initialized = False
        self._init_lock = threading.Lock()
        self._init_error: Optional[str] = None
        self._first_render = True

    def _ensure_initialized(self) -> bool:
        """Load the voice once. Returns True when one is ready to speak."""
        if self._initialized:
            return self._voice is not None
        if not self.enabled:
            return False

        with self._init_lock:
            if self._initialized:
                return self._voice is not None
            self._load_voice()
            self._initialized = True
            return self._voice is not None

    def _load_voice(self) -> None:
        """Load the Piper voice into ``_voice``, or set ``_init_error``.

        If no model is configured, the default voice is used; a missing catalogued voice is downloaded.
        """
        try:
            # Use configured path or default
            model_path = self.model_path
            if not model_path:
                model_path = _get_default_piper_model_path()
                debug_log(f"No model configured, using default: {model_path}", "tts")

            # Expand user path (e.g., ~/models/voice.onnx)
            model_path = os.path.expanduser(model_path)
            config_path = model_path + ".json"

            # Auto-download if model doesn't exist
            if not os.path.exists(model_path) or not os.path.exists(config_path):
                # Extract voice name from path for download
                voice_name = os.path.basename(model_path).replace(".onnx", "")

                print(f"🔊 Downloading Piper voice: {voice_name}", file=sys.stderr, flush=True)
                print("   This is a one-time download (~60MB)...", file=sys.stderr, flush=True)

                def progress(msg):
                    print(msg, file=sys.stderr, flush=True)

                downloaded_path = _download_piper_voice(voice_name, progress_callback=progress)

                emit_desktop_event(DesktopEvent.PIPER_DOWNLOAD_READY if downloaded_path
                                   else DesktopEvent.PIPER_DOWNLOAD_FAILED)
                if not downloaded_path:
                    self._init_error = f"Failed to download voice: {voice_name}"
                    debug_log(f"Piper TTS init failed: {self._init_error}", "tts")
                    return

                model_path = downloaded_path
                config_path = model_path + ".json"
                print("✓ Voice downloaded successfully!", file=sys.stderr, flush=True)

            # Final check that files exist
            if not os.path.exists(model_path):
                self._init_error = f"Model file not found: {model_path}"
                debug_log(f"Piper TTS init failed: {self._init_error}", "tts")
                return

            if not os.path.exists(config_path):
                self._init_error = f"Model config not found: {config_path}"
                debug_log(f"Piper TTS init failed: {self._init_error}", "tts")
                return

            debug_log(f"Piper TTS loading model: {model_path}", "tts")

            # Import piper and load model
            from ..utils.onnx_privacy import disable_onnxruntime_telemetry
            disable_onnxruntime_telemetry()
            from piper.voice import PiperVoice

            self._voice = PiperVoice.load(model_path, config_path)
            self._sample_rate = self._voice.config.sample_rate

            debug_log(f"Piper TTS initialized: sample_rate={self._sample_rate}", "tts")

        except ImportError as e:
            self._init_error = f"piper-tts not installed: {e}"
            debug_log(f"Piper TTS init failed: {self._init_error}", "tts")
        except Exception as e:
            self._init_error = f"Failed to load Piper model: {e}"
            debug_log(f"Piper TTS init failed: {self._init_error}", "tts")

    def render(self, text: str):
        """The whole of ``text`` as int16 samples and their rate, without playing it (used by the preview).

        Returns ``(None, rate)`` when no voice could load; ``_init_error`` then says why.
        """
        import numpy as np

        if not self._ensure_initialized():
            return None, self._sample_rate
        rate = self._sample_rate
        chunks = []
        for samples, rate, _ in self._chunks(iter([_preprocess_for_speech(text)]), threading.Event()):
            chunks.append(samples)
        samples = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)
        return samples, rate

    def _chunks(self, sentences: Iterator[str], cancelled: threading.Event):
        """Piper yields a chunk per sentence. Put the configured gap only between non-empty chunks."""
        import numpy as np

        config = self._synthesis_config()
        voice = self._voice
        rate = self._sample_rate
        pause = round(min(2.0, max(0.0, self.sentence_silence)) * rate)
        produced = False
        for text in sentences:
            if cancelled.is_set():
                return
            if self._first_render:
                emit_desktop_event(DesktopEvent.PIPER_RENDERING)
            for chunk in voice.synthesize(text, config):
                if cancelled.is_set():
                    return
                samples = chunk.audio_int16_array
                if not len(samples):
                    continue
                if self._first_render:
                    self._first_render = False
                    emit_desktop_event(DesktopEvent.PIPER_AUDIO_READY)
                if produced and pause:
                    yield np.zeros(pause, dtype=np.int16), rate, ""
                yield samples, rate, text
                text = ""
                produced = True
                if cancelled.is_set():
                    return

    def _synthesis_config(self):
        """Piper's settings for one reply."""
        from piper.config import SynthesisConfig
        return SynthesisConfig(
            speaker_id=self.speaker,
            length_scale=self.length_scale,
            noise_scale=self.noise_scale,
            noise_w_scale=self.noise_w,
        )

    def _prepare(self) -> None:
        self._ensure_initialized()
        self._warm_voice_outputs()

    def _warm_voice_outputs(self) -> None:
        """Let each output load its converter here: off the starting thread, DLL loads can deadlock."""
        for output in self.voice_outputs:
            warm = getattr(output, "warm", None)
            if warm is None:
                continue
            try:
                warm()
            except Exception as e:
                debug_log(f"Piper TTS voice output {output.name} warm-up failed: {type(e).__name__}", "tts")

    @property
    def is_ducked(self) -> bool:
        return self._duck_gain < 1.0

    def duck(self, gain: float = 0.15) -> None:
        """Lower the voice at once, within about one audio block, without stopping it."""
        self._duck_gain = max(0.0, min(1.0, float(gain)))
        active = self._active
        playing = active._audio if active is not None else None
        if playing is not None:
            playing.set_gain(self._duck_gain)

    def unduck(self) -> None:
        """Restore full volume."""
        self.duck(1.0)

    def _interrupt(self, shutdown: bool) -> Optional[threading.Thread]:
        self._duck_gain = 1.0
        return super()._interrupt(shutdown)

    def _open_voice_output(self) -> Tuple[Optional["VoiceOutput"], Optional["VoiceSink"]]:
        """The first enabled output that opens a sink for this reply, or ``(None, None)``."""
        for output in self.voice_outputs:
            try:
                if not output.enabled():
                    continue
                sink = output.open()
            except Exception as e:
                debug_log(f"Piper TTS voice output {output.name} unavailable ({type(e).__name__})", "tts")
                continue
            if sink is not None:
                return output, sink
            debug_log(f"Piper TTS voice output {output.name} unavailable at reply start", "tts")
        return None, None

    def _output_audio(self, output: "VoiceOutput", samples, rate: int) -> Optional[bytes]:
        """One chunk converted for the output, or None (which stops the output for this reply)."""
        try:
            return output.convert(samples, rate)
        except Exception as e:
            debug_log(f"Piper TTS voice output conversion failed: {type(e).__name__}", "tts")
            return None

    def _speak_once(self, reply: Utterance) -> None:
        if reply._cancelled.is_set():
            return
        if not self._ensure_initialized():
            if self._init_error:
                print(f"  ⚠️ Piper TTS: {self._init_error}", flush=True)
            return

        import sounddevice as sd

        start_time = time.monotonic()
        pc_audible = bool(self.pc_speakers_enabled)
        output, sink = self._open_voice_output()
        audio = _StreamedAudio(output=sink, scale=output.scale if sink is not None else None,
                               audible=pc_audible, reply=reply)
        reply._audio = audio
        audio.set_gain(self._duck_gain)
        audio._gain = self._duck_gain
        played_out = False

        def audio_callback(outdata, frames, time_info, status):
            if reply._cancelled.is_set():
                raise sd.CallbackAbort()
            if not audio.fill(outdata[:, 0]):
                raise sd.CallbackStop()

        try:
            for samples, rate, text in self._chunks(reply._sentences_to_speak(), reply._cancelled):
                if reply._cancelled.is_set():
                    return
                if audio.stream is None:
                    # A first-chunk fallback can change the rate. Establish the lead with the actual voice.
                    lead_in = round(_output_lead_ms(output) * rate / 1000) if sink is not None and pc_audible else 0
                    audio.add_lead(lead_in)
                pcm = self._output_audio(output, samples, rate) if audio.has_output else None
                if reply._cancelled.is_set():
                    return
                audio.append(samples, pcm, text)
                if audio.stream is None:
                    for attempt in range(2):
                        try:
                            with portaudio_lock:
                                if reply._cancelled.is_set():
                                    return
                                audio.stream = sd.OutputStream(samplerate=rate, channels=1, dtype="int16",
                                                               blocksize=1024, callback=audio_callback)
                                stream_opened(audio.stream)
                            break
                        except Exception:
                            if attempt or reply._cancelled.is_set() or not refresh_audio_devices(sd, pause_listener=True):
                                raise
                            debug_log("retrying speaker after device refresh", "tts")
                    with portaudio_lock:
                        if reply._cancelled.is_set():
                            return
                        audio.stream.start()
                    debug_log(f"TTS first audio {(time.monotonic() - start_time) * 1000:.0f} ms after synthesis began", "tts")
                    reply._started()
            audio.finish()
            if audio.stream is None or reply._cancelled.is_set():
                return

            duration = (audio.samples + lead_in) / rate
            debug_log(f"TTS synthesis complete, {duration:.2f}s including pauses and lead", "tts")
            reply._notify(reply._duration, duration)
            while audio.stream.active and not reply._cancelled.is_set():
                if audio.has_output:
                    # Flush the sink's final partial block before the delayed PC tail.
                    if audio.output_drained.wait(0.05):
                        audio.close_output(abort=reply._cancelled.is_set())
                else:
                    reply._cancelled.wait(0.05)
            played_out = not reply._cancelled.is_set()
        finally:
            if played_out:
                audio.close_output(abort=reply._cancelled.is_set())
            else:
                audio.abort()
            reply._audio = None
            self._duck_gain = 1.0
            with portaudio_lock:
                if audio.stream is not None:
                    stream, audio.stream = audio.stream, None
                    stream.close()
                    stream_closed(stream)


class KokoroTTS(PiperTTS):
    """Kokoro voices through the same streaming player as Piper (``output/tts.spec.md``, Kokoro).

    Kokoro is optional: whenever it cannot speak (its files are not downloaded yet, ONNX Runtime or the model
    fails to load) the reply is spoken with Piper and the reason is printed, so Jarvis is never mute. Missing
    files are fetched on a background thread when the engine starts; the first reply after they arrive loads
    Kokoro on the speaking thread and switches to it.
    """

    def __init__(self, *, kokoro_voice: str = kokoro.KOKORO_DEFAULT_VOICE, kokoro_speed: float = 1.0,
                 kokoro_device: str = "gpu", kokoro_model_dir: Optional[Path] = None, **piper_kwargs) -> None:
        super().__init__(**piper_kwargs)
        self.kokoro_device = kokoro_device
        self.kokoro_voice = kokoro_voice
        self.kokoro_speed = kokoro_speed
        self.kokoro_model_dir = kokoro_model_dir
        self.engine_in_use: Optional[str] = None  # "kokoro" or "piper" once a voice is loaded
        self.fallback_reason: Optional[str] = None
        self.kokoro_downloaded = threading.Event()  # set by the background download once every file is verified
        self._download_thread: Optional[threading.Thread] = None

    def _load_voice(self) -> None:
        try:
            self._use_kokoro(kokoro.load_kokoro_voice(self.kokoro_model_dir, self.kokoro_voice, self.kokoro_speed,
                                                      self.kokoro_device))
            return
        except kokoro.KokoroUnavailable as e:
            self._fall_back_to_piper(str(e))

    def _fall_back_to_piper(self, reason: str) -> None:
        """Load Piper in Kokoro's place and say why."""
        self.fallback_reason = reason
        print(f"⚠️ Kokoro voice unavailable: {reason}", flush=True)
        print("   🔁 Speaking with Piper instead", flush=True)
        debug_log("Kokoro unavailable; Piper speaks instead", "tts")
        self._voice = None
        self.engine_in_use = None
        super()._load_voice()
        if self._voice is not None:
            self.engine_in_use = "piper"

    def _use_kokoro(self, voice) -> None:
        self._voice = voice
        self._sample_rate = kokoro.SAMPLE_RATE
        self.engine_in_use = "kokoro"
        self.fallback_reason = None
        print(f"🔊 Kokoro voice ready: {kokoro.KOKORO_VOICES.get(self.kokoro_voice, self.kokoro_voice)} "
              f"on the {getattr(voice, 'device', 'processor')}", flush=True)

    def _prepare(self) -> None:
        super()._prepare()
        downloading = self._download_thread is not None and self._download_thread.is_alive()
        if self.engine_in_use != "kokoro" and not downloading and not kokoro.kokoro_files_present(self.kokoro_model_dir):
            self._download_thread = threading.Thread(target=self._download, daemon=True, name="kokoro-download")
            self._download_thread.start()

    def _download(self) -> None:
        print(f"📥 Downloading the Kokoro voice files ({kokoro.KOKORO_DOWNLOAD_MB} MB, one time)", flush=True)
        print("   🔁 Piper speaks until they are ready", flush=True)

        def progress(message: str) -> None:
            print(message, file=sys.stderr, flush=True)

        if kokoro.download_kokoro(self.kokoro_model_dir, progress):
            emit_desktop_event(DesktopEvent.KOKORO_DOWNLOAD_READY)
            print("✅ Kokoro voice files downloaded; Kokoro speaks from the next reply", flush=True)
            self.kokoro_downloaded.set()
        else:
            emit_desktop_event(DesktopEvent.KOKORO_DOWNLOAD_FAILED)
            print("⚠️ Kokoro voice files could not be downloaded; Piper keeps speaking", flush=True)
            print("   Choose Kokoro again in Settings to retry", flush=True)

    def _speak_once(self, reply: Utterance) -> None:
        # Switch on the speaking thread between utterances, even when the producer takes a long pause.
        if self.kokoro_downloaded.is_set() and self.engine_in_use != "kokoro":
            self.kokoro_downloaded.clear()
            try:
                self._use_kokoro(kokoro.load_kokoro_voice(self.kokoro_model_dir, self.kokoro_voice,
                                                         self.kokoro_speed, self.kokoro_device))
                self._initialized = True
            except kokoro.KokoroUnavailable as e:
                self.fallback_reason = str(e)
                print(f"⚠️ Kokoro voice unavailable: {e}", flush=True)
                print("   🔁 Piper keeps speaking", flush=True)
        super()._speak_once(reply)

    def _chunks(self, sentences: Iterator[str], cancelled: threading.Event):
        if self.engine_in_use != "kokoro":
            yield from super()._chunks(sentences, cancelled)
            return

        voice = self._voice
        produced = False
        for text in sentences:
            if cancelled.is_set():
                return
            try:
                for chunk in voice.synthesize(text, produced):
                    if cancelled.is_set():
                        return
                    samples = chunk.audio_int16_array
                    if len(samples):
                        yield samples, kokoro.SAMPLE_RATE, text
                        produced = True
                        text = ""
                    if cancelled.is_set():
                        return
            except Exception as exc:
                if cancelled.is_set():
                    return
                with self._init_lock:
                    if self._voice is voice:
                        self._fall_back_to_piper(f"Kokoro failed while speaking ({type(exc).__name__}: {exc})")
                if produced or self._voice is None:
                    raise
                # Before first audio, retry the failed sentence and carry on in the same voice.
                yield from super()._chunks(chain([text], sentences), cancelled)
                return


# The longest the PC voice waits for an extra voice output (extensions/extensions.spec.md, Voice outputs).
VOICE_OUTPUT_LEAD_MS_MAX = 500


def _output_lead_ms(output: "VoiceOutput") -> int:
    try:
        return max(0, min(VOICE_OUTPUT_LEAD_MS_MAX, int(output.lead_ms())))
    except Exception as e:
        debug_log(f"Piper TTS voice output lead unavailable ({type(e).__name__})", "tts")
        return 0


def _output_enabled(output: "VoiceOutput") -> bool:
    try:
        return bool(output.enabled())
    except Exception:
        return False


def create_tts_engine(
    engine: str = "piper",
    enabled: bool = True,
    voice: Optional[str] = None,
    rate: Optional[int] = None,
    # Chatterbox parameters
    device: str = "cuda",
    audio_prompt_path: Optional[str] = None,
    exaggeration: float = 0.5,
    cfg_weight: float = 0.5,
    # Piper parameters
    piper_model_path: Optional[str] = None,
    piper_speaker: Optional[int] = None,
    piper_length_scale: float = 1.0,
    piper_noise_scale: float = 0.667,
    piper_noise_w: float = 0.8,
    piper_sentence_silence: float = 0.2,
    piper_voice: str = PIPER_DEFAULT_VOICE,
    # Kokoro parameters
    kokoro_voice: str = kokoro.KOKORO_DEFAULT_VOICE,
    kokoro_speed: float = 1.0,
    kokoro_device: str = "gpu",
    # Voice outputs (extensions/extensions.spec.md, Voice outputs)
    pc_speakers_enabled: bool = True,
    voice_outputs: Sequence["VoiceOutput"] = (),
):
    """Factory function to create the appropriate TTS engine.

    Supported engines:
    - "piper" (default): Neural TTS with auto-download, exact duration tracking
    - "kokoro": more natural voices on ONNX Runtime, with Piper standing in until it can speak
    - "chatterbox": AI voice with emotion control (requires PyTorch)

    Piper and Kokoro feed the extra ``voice_outputs``; Chatterbox does not. ``piper_model_path`` (a custom
    voice file) wins over ``piper_voice`` (a catalogued voice).
    """
    if engine.lower() == "chatterbox":
        wanted = [o for o in voice_outputs if _output_enabled(o)] if enabled else []
        for output in wanted:
            print(f"🔈 The {output.name} voice needs the Piper or Kokoro voice engine", flush=True)
            print(f"   Chatterbox is selected, so the {output.name} stays silent; choose Piper or Kokoro in "
                  "Settings to hear it", flush=True)
            debug_log("Voice output unavailable with Chatterbox", "tts")
        return ChatterboxTTS(
            enabled=enabled,
            voice=voice,
            rate=rate,
            device=device,
            audio_prompt_path=audio_prompt_path,
            exaggeration=exaggeration,
            cfg_weight=cfg_weight,
            pc_speakers_enabled=pc_speakers_enabled,
        )
    piper_kwargs = dict(
        enabled=enabled,
        voice=voice,
        rate=rate,
        model_path=piper_model_path or str(piper_voice_path(piper_voice or PIPER_DEFAULT_VOICE)),
        speaker=piper_speaker,
        length_scale=piper_length_scale,
        noise_scale=piper_noise_scale,
        noise_w=piper_noise_w,
        sentence_silence=piper_sentence_silence,
        pc_speakers_enabled=pc_speakers_enabled,
        voice_outputs=voice_outputs,
    )
    if engine.lower() == "kokoro":
        return KokoroTTS(kokoro_voice=kokoro_voice, kokoro_speed=kokoro_speed, kokoro_device=kokoro_device,
                         **piper_kwargs)
    # Default to Piper TTS
    return PiperTTS(**piper_kwargs)
