"""The voice a satellite answers in: always a local one that is already on this PC, in an engine of its own.

The PC's live voice engine is never used: it plays aloud, and an extension may have given it a cloud voice."""
from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..debug import debug_log
from ..output.kokoro import KOKORO_DEFAULT_VOICE, KOKORO_VOICES, kokoro_files_present
from ..output.piper_voices import piper_voice, piper_voice_downloaded, piper_voices
from ..output.tts import PIPER_DEFAULT_VOICE, create_tts_engine

KOKORO, PIPER = "kokoro", "piper"


def is_voice(voice: Any) -> bool:
    """Whether ``voice`` is ``kokoro:<voice>`` or ``piper:<voice>`` from the lists Jarvis offers."""
    if not isinstance(voice, str):
        return False
    engine, _, name = voice.partition(":")
    return (engine == KOKORO and name in KOKORO_VOICES) or (engine == PIPER and piper_voice(name) is not None)


def _on_disk(voice: str) -> bool:
    engine, _, name = voice.partition(":")
    return kokoro_files_present() if engine == KOKORO else piper_voice_downloaded(name)


def _pc_piper(cfg) -> str:
    voice = f"{PIPER}:{getattr(cfg, 'tts_piper_voice', '')}"
    return voice if is_voice(voice) else f"{PIPER}:{PIPER_DEFAULT_VOICE}"


def wanted_voice(cfg) -> str:
    """``voice_link_voice``, or the PC's own voice when that is Kokoro or Piper, or its Piper voice."""
    chosen = getattr(cfg, "voice_link_voice", "")
    if is_voice(chosen):
        return chosen
    if str(getattr(cfg, "tts_engine", "")).lower() == KOKORO:
        own = f"{KOKORO}:{getattr(cfg, 'tts_kokoro_voice', '')}"
        return own if is_voice(own) else f"{KOKORO}:{KOKORO_DEFAULT_VOICE}"
    return _pc_piper(cfg)


def usable_voice(cfg, wanted: str = "") -> Optional[str]:
    """``wanted`` (or ``wanted_voice``) when its files are on this PC, else a Piper voice that is, else ``None``.
    Nothing is downloaded for a satellite."""
    wanted = wanted or wanted_voice(cfg)
    return wanted if _on_disk(wanted) else _piper_on_disk(cfg)


def _piper_on_disk(cfg) -> Optional[str]:
    candidates = [_pc_piper(cfg)] + [f"{PIPER}:{key}" for key in piper_voices()]
    return next((voice for voice in candidates if _on_disk(voice)), None)


def available_voices(cfg) -> List[Dict[str, str]]:
    """The voices whose files are on this PC, as ``{"id", "name"}``."""
    found = [{"id": f"{KOKORO}:{key}", "name": f"Kokoro {label}"} for key, label in KOKORO_VOICES.items()
             ] if kokoro_files_present() else []
    return found + [{"id": f"{PIPER}:{key}", "name": f"Piper {voice.label}"} for key, voice in piper_voices().items()
                    if piper_voice_downloaded(key)]


def voice_choices() -> List[Tuple[str, str]]:
    """Every selectable voice for Settings, the default first."""
    return ([("", "Same as Jarvis on this PC")]
            + [(f"{KOKORO}:{key}", f"Kokoro {label}") for key, label in KOKORO_VOICES.items()]
            + [(f"{PIPER}:{key}", f"Piper {voice.label}") for key, voice in piper_voices().items()])


class LinkVoice:
    """Renders replies for satellites, one at a time, keeping the last voice used loaded."""

    def __init__(self, settings: Callable[[], Any]) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._loaded: Optional[str] = None
        self._engine = None

    def current(self) -> Optional[str]:
        return usable_voice(self._settings())

    def _engine_for(self, voice: str):
        if self._engine is None or self._loaded != voice:
            cfg = self._settings()
            engine, _, name = voice.partition(":")
            debug_log(f"voice link speaks with {voice}", "voicelink")
            self._engine = create_tts_engine(
                engine=engine, enabled=True, voice_outputs=(),
                # With Kokoro this is its stand-in, so it is one that needs no download when there is any.
                piper_voice=name if engine == PIPER else (_piper_on_disk(cfg) or _pc_piper(cfg)).partition(":")[2],
                piper_length_scale=cfg.tts_piper_length_scale, piper_noise_scale=cfg.tts_piper_noise_scale,
                piper_noise_w=cfg.tts_piper_noise_w,
                kokoro_voice=name if engine == KOKORO else KOKORO_DEFAULT_VOICE,
                kokoro_speed=cfg.tts_kokoro_speed, kokoro_device=cfg.tts_kokoro_device)
            self._loaded = voice
        return self._engine

    def render(self, text: str, voice: str = "") -> Optional[Tuple[bytes, int]]:
        """``text`` as 16-bit mono samples and their rate, or ``None`` when no voice on this PC could speak it."""
        usable = usable_voice(self._settings(), voice)
        if usable is None:
            debug_log("voice link has no voice on disk", "voicelink")
            return None
        with self._lock:
            samples, rate = self._engine_for(usable).render(text)
        if samples is None or not len(samples):
            return None
        return samples.astype("<i2").tobytes(), int(rate)

    def warm(self) -> None:
        """Load the default voice so the first answer does not wait for it."""
        try:
            self.render("Ready.")
        except Exception as exc:
            debug_log(f"voice link could not warm its voice: {type(exc).__name__}", "voicelink")
