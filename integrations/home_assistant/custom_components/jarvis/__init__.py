"""Jarvis: the ears, brain and voice of an Assist pipeline, running on the owner's own computer."""
from __future__ import annotations

from dataclasses import dataclass, field

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import JarvisClient, JarvisError, JarvisUnpaired

PLATFORMS = [Platform.CONVERSATION, Platform.STT, Platform.TTS]


@dataclass
class JarvisData:
    """What the entities share."""

    client: JarvisClient
    voices: list[dict[str, str]] = field(default_factory=list)


type JarvisConfigEntry = ConfigEntry[JarvisData]


def _client(hass: HomeAssistant, entry: ConfigEntry) -> JarvisClient:
    return JarvisClient(async_get_clientsession(hass), entry.data[CONF_HOST], entry.data[CONF_PORT],
                        entry.data[CONF_TOKEN])


async def async_setup_entry(hass: HomeAssistant, entry: JarvisConfigEntry) -> bool:
    """Connect to Jarvis. Home Assistant keeps retrying while the computer is off."""
    client = _client(hass, entry)
    try:
        status = await client.status()
    except JarvisUnpaired as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except JarvisError as err:
        raise ConfigEntryNotReady(str(err)) from err
    entry.runtime_data = JarvisData(client, status.get("voices", []))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: JarvisConfigEntry) -> bool:
    """Take the entities away."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget the pairing on the Jarvis side too, when it can be reached."""
    try:
        await _client(hass, entry).unpair()
    except JarvisError:
        pass
