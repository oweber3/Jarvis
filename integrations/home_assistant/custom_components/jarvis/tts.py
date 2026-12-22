"""Jarvis as the text-to-speech engine of an Assist pipeline."""
from __future__ import annotations

from typing import Any

from homeassistant.components import tts
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import JarvisConfigEntry
from .client import JarvisError
from .const import SPEECH_LANGUAGES
from .entity import JarvisEntity


async def async_setup_entry(hass: HomeAssistant, entry: JarvisConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Add the text-to-speech engine."""
    async_add_entities([JarvisTextToSpeech(entry)])


class JarvisTextToSpeech(JarvisEntity, tts.TextToSpeechEntity):
    """A voice on the computer: the one chosen in Jarvis, or the one picked in the pipeline."""

    _attr_name = "Text-to-speech"
    _attr_supported_languages = SPEECH_LANGUAGES
    _attr_default_language = "en-GB"
    _attr_supported_options = [tts.ATTR_VOICE]

    def __init__(self, entry: JarvisConfigEntry) -> None:
        super().__init__(entry, "tts")

    @callback
    def async_get_supported_voices(self, language: str) -> list[tts.Voice] | None:
        """The voices on the computer, as they were when Home Assistant connected."""
        return [tts.Voice(voice["id"], voice["name"]) for voice in self._entry.runtime_data.voices] or None

    async def async_get_tts_audio(self, message: str, language: str, options: dict[str, Any]) -> tts.TtsAudioType:
        """``message`` as a WAV; Home Assistant converts it for the satellite."""
        try:
            return "wav", await self.client.speak(message, options.get(tts.ATTR_VOICE))
        except JarvisError as err:
            self.failed(err)
            return None, None
