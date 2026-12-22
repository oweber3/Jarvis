"""The phone access web server: the phone app's static files and a token-protected JSON API, over HTTP or HTTPS.

Standard library only. Clients outside private networks are refused before anything else, every API call
except pairing needs a paired device's token, and nothing about a request (token, text, name, audio) is
logged. The chat routes are the web chat's (``webchat/api.py``); this adds pairing, confirmations, unpairing,
the spoken request and the reply audio. See ``remote.spec.md``.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional
from urllib.parse import parse_qs, unquote, urlsplit

from ..debug import debug_log
from ..utils.local_guard import asset_file
from ..webchat.api import POLL_TIMEOUT_SEC, ChatApi, Refused as _Refused
from ..webchat.static_files import StaticFiles, cache_control
from ..webchat.uploads import MAX_UPLOAD_BYTES
from .http_base import MAX_BODY_BYTES, GuardedHandler, PrivateHTTPServer, private_http_server
from .networks import is_allowed_client, is_own_host, pc_name
from .phone import PhoneState
from .tls import ReloadingContext, TLSConfig
from .voice import MAX_VOICE_BYTES, PhoneVoice

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/pcm-worklet.js": ("pcm-worklet.js", "text/javascript; charset=utf-8"),
}
CONTENT_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".json": "application/json",
    ".woff2": "font/woff2",
}

_AUDIO_PATH = re.compile(r"^/api/audio/([0-9a-f]{32})$")
_OCTET_ROUTES = frozenset({"/api/voice", "/api/attachments"})


@dataclass(frozen=True)
class ServerSettings:
    host: str
    port: int
    quick_actions: List[str] = field(default_factory=list)
    allow_confirm: bool = True
    poll_timeout_sec: float = POLL_TIMEOUT_SEC
    tls: Optional[TLSConfig] = None
    tls_host: str = ""
    static_dir: Path = STATIC_DIR


class RemoteServer:
    """Serves the phone app for ``hub`` (the shared ``ChatHub``) with devices from ``store``.

    ``backend`` is the remote ``DaemonBackend`` (or a fake): confirmations, statistics and speech."""

    def __init__(self, hub, store, backend, settings: ServerSettings, *,
                 client_filter: Callable[[str], bool] = is_allowed_client) -> None:
        self.hub = hub
        self.store = store
        self.settings = settings
        self._client_filter = client_filter
        own_name = pc_name()
        extra = (settings.tls_host.lower(),) if settings.tls_host else ()
        self._host_allowed: Callable[[str], bool] = lambda name: is_own_host(name, own_name, extra)
        self.secure = settings.tls is not None
        self.voice = PhoneVoice(backend, hub)
        self.state = PhoneState(backend, self.voice, hub, quick_actions=settings.quick_actions,
                                allow_confirm=settings.allow_confirm, secure=self.secure)
        self.api = ChatApi(hub, surface="phone", origin="phone", poll_timeout_sec=settings.poll_timeout_sec,
                           snapshot_extra=self.state.snapshot, voice=self.voice)
        self._httpd: Optional[PrivateHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        return self._httpd.server_address[1] if self._httpd is not None else self.settings.port

    def start(self) -> None:
        """Bind and serve on a background thread. Raises ``OSError`` when the address cannot be bound and
        ``TLSError`` when the certificate cannot be used."""
        tls = ReloadingContext(self.settings.tls.cert, self.settings.tls.key) if self.settings.tls else None
        httpd = private_http_server(self.settings.host, self.settings.port, _make_handler(self), tls=tls)
        self._httpd = httpd
        self.hub.start()
        self.hub.watch(self.state.signal)
        self._thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.25},
                                        name="jarvis-remote-http", daemon=True)
        self._thread.start()
        debug_log(f"remote: serving {'HTTPS' if tls else 'HTTP'} on port {self.port}", "remote")

    def stop(self) -> None:
        self.hub.unwatch(self.state.signal)
        self.voice.shutdown()
        self.hub.stop()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        debug_log("remote: stopped", "remote")


def _make_handler(server: RemoteServer):
    api = server.api
    tls = server.secure
    files = StaticFiles()

    class Handler(GuardedHandler):
        store = server.store
        client_allowed = staticmethod(server._client_filter)
        host_allowed = staticmethod(server._host_allowed)

        def _limit(self, path: str) -> int:
            if (self.command, path) == ("POST", "/api/voice"):
                return MAX_VOICE_BYTES
            if api.is_upload(self.command, path):
                return MAX_UPLOAD_BYTES
            return MAX_BODY_BYTES

        # -- dispatch ------------------------------------------------------------------

        def _handle(self) -> None:
            path = urlsplit(self.path).path
            is_api = path.startswith("/api/")
            # A link from another site may open the app; only the API refuses cross-site fetches.
            self._refuse_foreign(check_site=is_api)
            self._require_content_type(path, _OCTET_ROUTES)
            if self.command in ("GET", "HEAD") and not is_api:
                self._static(path)
                return
            if not is_api:
                raise _Refused(404, "not_found")
            if self.command == "POST" and path == "/api/pair":
                self._pair()
                return
            device = self._device()
            if self._phone_route(device, path):
                return
            body = {"bytes": self._raw_body} if api.is_upload(self.command, path) else self._body()
            if self._body_error is not None:
                raise self._body_error
            status, payload = api.dispatch(self.command, path, parse_qs(urlsplit(self.path).query), body, device.id)
            self._json(status, payload)

        def _phone_route(self, device, path: str) -> bool:
            """The routes only a phone has. True when one answered."""
            command = self.command
            if (command, path) == ("POST", "/api/confirm"):
                self._confirm()
            elif (command, path) == ("POST", "/api/unpair"):
                server.store.revoke(device.id)
                self._json(200, {"ok": True})
            elif (command, path) == ("POST", "/api/voice"):
                status, payload = server.voice.handle_audio(device.id, self._bytes(), secure=tls,
                                                            alive=lambda: not self._client_gone())
                self._json(status, payload)
            elif (command, path) == ("POST", "/api/stop"):
                server.voice.cancel()   # a spoken request still being transcribed is dropped too
                return False
            elif command == "GET" and _AUDIO_PATH.match(path):
                clip = server.voice.fetch(_AUDIO_PATH.match(path).group(1), device.id)
                if clip is None:
                    raise _Refused(404, "not_found")
                self._send(200, clip, "audio/wav", api_response=True)
            else:
                return False
            return True

        # -- static files ----------------------------------------------------------------

        def _static(self, path: str) -> None:
            root = Path(server.settings.static_dir)
            if path in STATIC_FILES:
                name, content_type = STATIC_FILES[path]
                target = root / name
            elif path.startswith("/assets/"):
                target = asset_file(root / "assets", unquote(path[len("/assets/"):]))
                if target is None:
                    raise _Refused(404, "not_found")
                content_type = CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
            else:
                raise _Refused(404, "not_found")
            if not target.is_file():
                raise _Refused(404, "not_found")
            body, encoding = files.body(target, self.headers.get("Accept-Encoding"))
            self._send(200, body, content_type, api_response=False, cache=cache_control(path), encoding=encoding,
                       varies=files.varies(target))

        # -- endpoints -------------------------------------------------------------------

        def _confirm(self) -> None:
            if not server.state.allow_confirm:
                raise _Refused(403, "confirm_disabled")
            body = self._body()
            request_id, approve = body.get("id"), body.get("approve")
            if not isinstance(request_id, str) or not isinstance(approve, bool):
                raise _Refused(400, "bad_answer")
            if not server.state.answer(request_id, approve):
                raise _Refused(409, "not_pending")
            self._json(200, {"ok": True})

    return Handler
