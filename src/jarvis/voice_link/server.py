"""The voice link's web server: speech to text, one reply and text to speech, for a paired Home Assistant.

A small sibling of phone access on the same guards (``remote/http_base.py``), with a port, a switch and paired
devices of its own. See ``voice_link.spec.md``, API.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlsplit

from ..debug import debug_log
from ..remote.http_base import MAX_BODY_BYTES, GuardedHandler, PrivateHTTPServer, private_http_server
from ..remote.networks import is_allowed_client, is_own_host, pc_name
from ..remote.voice import MAX_VOICE_BYTES, MIN_VOICE_BYTES, float_samples, speakable, wav_bytes
from ..webchat.api import Refused
from .backend import LinkError
from .voices import is_voice

MAX_TEXT_CHARS = 4000
MAX_CONVERSATION_ID_CHARS = 128
_AUDIO = "/api/transcribe"
_STATUS = {"busy": 503, "unavailable": 503, "timeout": 504, "no_reply": 502, "cancelled": 499}


@dataclass(frozen=True)
class LinkSettings:
    host: str
    port: int


class VoiceLinkServer:
    """Serves ``backend`` (the link's ``DaemonBackend``) to the devices paired in ``store``."""

    def __init__(self, store, backend, settings: LinkSettings, *,
                 client_filter: Callable[[str], bool] = is_allowed_client) -> None:
        self.store, self.backend, self.settings = store, backend, settings
        self.client_filter = client_filter
        own_name = pc_name()
        self.host_allowed: Callable[[str], bool] = lambda name: is_own_host(name, own_name)
        self._httpd: Optional[PrivateHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        return self._httpd.server_address[1] if self._httpd is not None else self.settings.port

    def start(self) -> None:
        """Bind and serve on a background thread. Raises ``OSError`` when the address cannot be bound."""
        self._httpd = private_http_server(self.settings.host, self.settings.port, _make_handler(self),
                                          log_tag="voicelink")
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.25},
                                        name="jarvis-voice-link", daemon=True)
        self._thread.start()
        debug_log(f"voice link serving on port {self.port}", "voicelink")

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        debug_log("voice link stopped", "voicelink")


def _text(body: dict) -> str:
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise Refused(400, "bad_text")
    if len(text) > MAX_TEXT_CHARS:
        raise Refused(413, "too_long")
    return text.strip()


def _make_handler(server: VoiceLinkServer):
    backend = server.backend

    class Handler(GuardedHandler):
        store = server.store
        client_allowed = staticmethod(server.client_filter)
        host_allowed = staticmethod(server.host_allowed)
        log_tag = "voicelink"

        def _limit(self, path: str) -> int:
            return MAX_VOICE_BYTES if (self.command, path) == ("POST", _AUDIO) else MAX_BODY_BYTES

        def _handle(self) -> None:
            path = urlsplit(self.path).path
            self._refuse_foreign(check_site=True)
            self._require_content_type(path, (_AUDIO,))
            route = (self.command, path)
            if route == ("POST", "/api/pair"):
                self._pair()
                return
            answer = {
                ("GET", "/api/status"): self._status, ("POST", _AUDIO): self._transcribe,
                ("POST", "/api/converse"): self._converse, ("POST", "/api/speak"): self._speak,
                ("POST", "/api/unpair"): self._unpair,
            }.get(route)
            if answer is None:
                raise Refused(404, "not_found")
            answer(self._device())

        def _status(self, _device) -> None:
            reason = backend.voice_reason()
            self._json(200, {"speech_to_text": f"stt_{reason}" if reason else None,
                             "voice": backend.voice.current(), "voices": backend.voices()})

        def _transcribe(self, _device) -> None:
            pcm = self._bytes()
            if len(pcm) % 2:
                raise Refused(400, "bad_audio")
            reason = backend.voice_reason()
            if reason:
                raise Refused(503, f"stt_{reason}")
            if len(pcm) < MIN_VOICE_BYTES:
                self._json(200, {"text": ""})
                return
            try:
                text = (backend.transcribe(float_samples(pcm)) or "").strip()
            except Exception as exc:
                debug_log(f"voice link transcription failed: {type(exc).__name__}", "voicelink")
                raise Refused(500, "stt_failed")
            self._json(200, {"text": text})

        def _converse(self, device) -> None:
            body = self._body()
            text = _text(body)
            conversation = body.get("conversation_id") or ""
            if not isinstance(conversation, str) or len(conversation) > MAX_CONVERSATION_ID_CHARS:
                raise Refused(400, "bad_conversation")
            try:
                reply = backend.converse(device.id, text, conversation, alive=lambda: not self._client_gone())
            except LinkError as problem:
                raise Refused(_STATUS.get(problem.error, 503), problem.error)
            self._json(200, {"reply": reply})

        def _speak(self, _device) -> None:
            body = self._body()
            text, voice = _text(body), body.get("voice") or ""
            if voice and not is_voice(voice):
                raise Refused(400, "unknown_voice")
            try:
                speech = backend.speak(speakable(text), voice)
            except Exception as exc:
                debug_log(f"voice link could not speak: {type(exc).__name__}", "voicelink")
                speech = None
            if speech is None:
                raise Refused(503, "tts_unavailable")
            self._send(200, wav_bytes(*speech), "audio/wav", api_response=True)

        def _unpair(self, device) -> None:
            server.store.revoke(device.id)
            self._json(200, {"ok": True})

    return Handler
