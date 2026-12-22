"""What the three Jarvis entities have in common."""
from __future__ import annotations

import logging

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity

from . import JarvisConfigEntry
from .client import JarvisClient, JarvisError, JarvisUnpaired
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


class JarvisEntity(Entity):
    """One part of Jarvis."""

    _attr_has_entity_name = True

    def __init__(self, entry: JarvisConfigEntry, part: str) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{part}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Jarvis",
                                            entry_type=DeviceEntryType.SERVICE)

    @property
    def client(self) -> JarvisClient:
        """The connection to Jarvis."""
        return self._entry.runtime_data.client

    def failed(self, err: JarvisError) -> str:
        """Log why Jarvis did not answer, ask for a new pairing if that is why, and return the reason."""
        _LOGGER.warning("%s", err)
        if isinstance(err, JarvisUnpaired):
            self._entry.async_start_reauth(self.hass)
        return str(err)
