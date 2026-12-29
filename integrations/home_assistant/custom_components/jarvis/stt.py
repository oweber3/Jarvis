"""Jarvis as the speech-to-text engine of an Assist pipeline."""
from __future__ import annotations

from collections.abc import AsyncIterable

from homeassistant.components import stt
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import JarvisConfigEntry
from .client import JarvisError, read_pcm
from .const import SPEECH_LANGUAGES
from .entity import JarvisEntity


async def async_setup_entry(hass: HomeAssistant, entry: JarvisConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Add the speech-to-text engine."""
    async_add_entities([JarvisSpeechToText(entry)])


class JarvisSpeechToText(JarvisEntity, stt.SpeechToTextEntity):
    """Jarvis's own speech model, on the computer."""

    _attr_name = "Speech-to-text"

    def __init__(self, entry: JarvisConfigEntry) -> None:
        super().__init__(entry, "stt")

    @property
    def supported_languages(self) -> list[str]:
        return SPEECH_LANGUAGES

    @property
    def supported_formats(self) -> list[stt.AudioFormats]:
        return [stt.AudioFormats.WAV]

    @property
    def supported_codecs(self) -> list[stt.AudioCodecs]:
        return [stt.AudioCodecs.PCM]

    @property
    def supported_bit_rates(self) -> list[stt.AudioBitRates]:
        return [stt.AudioBitRates.BITRATE_16]

    @property
    def supported_sample_rates(self) -> list[stt.AudioSampleRates]:
        return [stt.AudioSampleRates.SAMPLERATE_16000]

    @property
    def supported_channels(self) -> list[stt.AudioChannels]:
        return [stt.AudioChannels.CHANNEL_MONO]

    async def async_process_audio_stream(self, metadata: stt.SpeechMetadata,
                                         stream: AsyncIterable[bytes]) -> stt.SpeechResult:
        """Collect what the satellite recorded and have Jarvis write it out."""
        pcm = await read_pcm(stream)
        try:
            text = await self.client.transcribe(pcm)
        except JarvisError as err:
            self.failed(err)
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)
        return stt.SpeechResult(text, stt.SpeechResultState.SUCCESS)
