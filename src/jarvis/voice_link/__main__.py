"""The voice link from a terminal: ``python -m jarvis.voice_link pair | devices | revoke <id>``."""
from __future__ import annotations

import sys
from datetime import datetime

from ..remote.networks import local_addresses
from ..remote.pairing import CODE_TTL_SEC
from ..remote.runtime import devices_directory
from .store import link_store


def _when(stamp: float) -> str:
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M") if stamp else "never"


def main(argv=None) -> int:
    from .. import config
    for stream in (sys.stdout, sys.stderr):  # a Windows console may not default to UTF-8, and lines start with emoji
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = list(sys.argv[1:] if argv is None else argv)
    cfg = config.load_settings()
    store = link_store(devices_directory(cfg))
    command = args[0] if args else "devices"

    if command == "pair" and len(args) == 1:
        code = store.start_pairing()
        print("🏠 Pair Home Assistant with Jarvis")
        if not cfg.voice_link_enabled:
            print("   ⚠️ The voice link is off. Turn it on in Settings > Connections > Home Assistant voice and restart "
                  "Jarvis.")
        print("   🔗 This PC's addresses (from another house, use the one that starts with 100.):")
        for address in local_addresses():
            print(f"      {address}")
        print(f"   🔌 Port: {cfg.voice_link_port}")
        print(f"   🔑 Pairing code: {code}")
        print(f"   ⏳ Valid for {CODE_TTL_SEC // 60} minutes, once.")
        return 0

    if command == "devices":
        devices = store.devices()
        print(f"🏠 Paired with the voice link: {len(devices)}")
        for device in devices:
            print(f"   🔊 {device.name}  (id {device.id})")
            print(f"      ➕ added {_when(device.created_at)}   👀 last seen {_when(device.last_seen)}")
        return 0

    if command == "revoke" and len(args) == 2:
        if store.revoke(args[1]):
            print(f"🗑️ Removed {args[1]}")
            return 0
        print(f"❌ Nothing is paired with id {args[1]}")
        return 1

    print("❓ Usage: python -m jarvis.voice_link pair | devices | revoke <id>")
    return 2


if __name__ == "__main__":
    sys.exit(main())
