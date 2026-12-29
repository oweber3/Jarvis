"""Starting and stopping the web chat with the daemon.

The chat hub and its store are shared with phone access (``remote/remote.spec.md``, One hub, two servers):
``acquire_hub`` hands out the one hub, creating it for the first user, and ``release_hub`` lets the store go
when the last user has released it. Each server starts and stops the hub it was given.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Optional

from ..debug import debug_log
from ..memory.chat_store import ChatStore
from .hub import ChatHub
from .server import ServerSettings, WebChatServer

LOOPBACK = "127.0.0.1"


@dataclass
class _Shared:
    hub: ChatHub
    store: ChatStore
    users: int = 0


_lock = threading.RLock()
_server: Optional[WebChatServer] = None
_shared: Optional[_Shared] = None


def acquire_hub(cfg, *, backend=None) -> ChatHub:
    """The chat hub shared by the web chat and phone access, created on first use. Every call is paired
    with one ``release_hub``. The hub is not started here: the server that serves it starts and stops it."""
    global _shared
    with _lock:
        if _shared is None:
            if backend is None:
                from .backend import DaemonBackend
                backend = DaemonBackend()
            store = ChatStore(str(cfg.db_path))
            _shared = _Shared(ChatHub(backend, store), store)
            debug_log("webchat: chat hub created", "webchat")
        _shared.users += 1
        return _shared.hub


def release_hub() -> None:
    """Give the hub back; the last release closes the chat store."""
    global _shared
    with _lock:
        if _shared is None:
            return
        _shared.users -= 1
        if _shared.users <= 0:
            _shared.store.close()
            _shared = None
            debug_log("webchat: chat hub released", "webchat")


def start(cfg, *, backend=None) -> Optional[WebChatServer]:
    """Prefer the configured port. Let the OS allocate a free port if it is unavailable."""
    global _server
    port = int(cfg.web_chat_port)
    with _lock:
        _stop_locked()
        try:
            hub = acquire_hub(cfg, backend=backend)
        except Exception as exc:
            debug_log(f"webchat: could not open the chat store: {type(exc).__name__}", "webchat")
            print("⚠️ Chat storage is unavailable. Check the data folder and restart listening.", flush=True)
            return None
        for candidate in dict.fromkeys((port, 0)):
            server = WebChatServer(hub, ServerSettings(host=LOOPBACK, port=candidate))
            server.requested_port = port
            try:
                server.start()
            except OSError as exc:
                debug_log(f"webchat: could not bind {LOOPBACK}:{candidate}: {type(exc).__name__}", "webchat")
                continue
            _server = server
            break
        else:
            release_hub()
            print("⚠️ Chat could not bind a local port. Check Settings > General and restart listening.", flush=True)
            return None
    print(f"💬 Web chat is on (port {server.port}, this computer only)", flush=True)
    return server


def _stop_locked() -> None:
    global _server
    if _server is not None:
        try:
            _server.stop()
        except Exception as exc:
            debug_log(f"webchat: stop failed: {type(exc).__name__}", "webchat")
        _server = None
        release_hub()


def stop() -> None:
    with _lock:
        _stop_locked()


def current() -> Optional[WebChatServer]:
    with _lock:
        return _server
