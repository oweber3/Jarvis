"""Starting and stopping the voice link with the daemon. Nothing runs unless the user turned it on."""
from __future__ import annotations

import threading
from typing import Optional

from ..debug import debug_log
from ..remote.networks import local_addresses
from ..remote.runtime import devices_directory
from .server import LinkSettings, VoiceLinkServer
from .store import link_store

_lock = threading.RLock()
_server: Optional[VoiceLinkServer] = None


def start(cfg, *, backend=None) -> Optional[VoiceLinkServer]:
    """Serve the voice link when ``voice_link_enabled`` is on. Returns the server, or ``None``."""
    global _server
    if getattr(cfg, "voice_link_enabled", False) is not True:
        debug_log("voice link is off", "voicelink")
        return None
    if backend is None:
        from .backend import DaemonBackend
        backend = DaemonBackend()
    settings = LinkSettings(host=cfg.voice_link_host, port=int(cfg.voice_link_port))
    with _lock:
        stop()
        server = VoiceLinkServer(link_store(devices_directory(cfg)), backend, settings)
        try:
            server.start()
        except OSError as exc:
            debug_log(f"voice link could not bind port {settings.port}: {type(exc).__name__}", "voicelink")
            print(f"⚠️ The Home Assistant voice link could not start on {settings.host}:{settings.port}", flush=True)
            print(f"   💡 {exc.strerror or exc}. Pick another port in Settings > Connections > Home Assistant voice.",
                  flush=True)
            return None
        _server = server
    threading.Thread(target=backend.voice.warm, name="jarvis-voice-link-voice", daemon=True).start()
    print(f"🏠 Home Assistant voice link is on (port {server.port})", flush=True)
    for address in local_addresses():
        print(f"   🔗 {address}:{server.port}", flush=True)
    print("   🔑 Pair Home Assistant: python -m jarvis.voice_link pair", flush=True)
    return server


def stop() -> None:
    global _server
    with _lock:
        if _server is not None:
            try:
                _server.stop()
            except Exception as exc:
                debug_log(f"voice link stop failed: {type(exc).__name__}", "voicelink")
            _server = None
