"""Which Home Assistants may use the voice link: phone access's pairing, in files of its own."""
from __future__ import annotations

from ..remote.pairing import DeviceStore

DEVICES_FILE = "voice_link_devices.json"
PAIRING_FILE = "voice_link_pairing.json"


def link_store(directory) -> DeviceStore:
    """The voice link's paired devices in ``directory``. A phone's token means nothing here, nor the reverse."""
    return DeviceStore(directory, devices_file=DEVICES_FILE, pairing_file=PAIRING_FILE,
                       default_name="Home Assistant")
