"""The guarded HTTP layer under Jarvis's own network servers: phone access and the voice link.

Standard library only. Clients outside private networks are refused before a byte of their request is parsed,
bodies are bounded, a paired device's token identifies the caller, and nothing about a request (token, text,
name, audio) is logged. A server subclasses ``GuardedHandler`` with its routes in ``_handle``. See
``remote.spec.md``, Server.
"""
from __future__ import annotations

import json
import select
import socket
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

from ..debug import debug_log
from ..utils.local_guard import refusal
from ..webchat.api import Refused
from .tls import ReloadingContext

MAX_BODY_BYTES = 64 * 1024
DRAIN_LIMIT_BYTES = 1024 * 1024
HANDSHAKE_TIMEOUT_SEC = 10.0

SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    # Only the phone's own page may ask for the microphone (voice); nothing may ask for the camera or location.
    "Permissions-Policy": "microphone=(self), camera=(), geolocation=()",
}


class PrivateHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    tls: Optional[ReloadingContext] = None
    log_tag = "remote"

    def server_bind(self) -> None:
        # Windows lets another socket of the same user bind a port that is already bound, and take its
        # connections, unless the first one asked for exclusive use.
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()

    def get_request(self):
        sock, address = super().get_request()
        if self.tls is not None:
            # Wrapped here, handshaken on the connection's own thread (the handler's setup), so a client that
            # stalls in the handshake never blocks the accept loop.
            sock = self.tls.context().wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, address

    def handle_error(self, request, client_address) -> None:
        # A failed handshake or a dropped connection is not worth a traceback.
        debug_log(f"{self.log_tag}: a connection failed before its request", self.log_tag)


class _PrivateHTTPServerV6(PrivateHTTPServer):
    address_family = socket.AF_INET6


def private_http_server(host: str, port: int, handler, *, tls: Optional[ReloadingContext] = None,
                        log_tag: str = "remote") -> PrivateHTTPServer:
    """Bind ``host:port`` (IPv4 or IPv6). Raises ``OSError`` when it cannot be bound."""
    httpd = (_PrivateHTTPServerV6 if ":" in host else PrivateHTTPServer)((host, port), handler)
    httpd.tls, httpd.log_tag = tls, log_tag
    return httpd


def declares(content_type: Optional[str], expected: str) -> bool:
    """A page can only send ``application/json`` or ``application/octet-stream`` to another origin after a CORS
    preflight this server never answers, so such a body cannot come from a plain form post on another site."""
    return (content_type or "").split(";")[0].strip().lower() == expected


class GuardedHandler(BaseHTTPRequestHandler):
    """One request behind the guards. A server sets ``store`` (its paired devices), ``client_allowed`` and
    ``host_allowed``, and answers in ``_handle``, raising ``Refused`` for an error."""

    store = None
    client_allowed: Callable[[str], bool]
    host_allowed: Callable[[str], bool]
    log_tag = "remote"

    server_version = "Jarvis"
    sys_version = ""
    # A client that stalls mid-request (an upload can be large) frees its thread and buffer after this.
    timeout = 60

    def setup(self) -> None:
        if isinstance(self.request, ssl.SSLSocket):
            self.request.settimeout(HANDSHAKE_TIMEOUT_SEC)
            self.request.do_handshake()
        super().setup()

    def handle(self) -> None:
        if self.client_allowed(self.client_address[0]):
            super().handle()
            return
        # Refused before a byte of the request is parsed, so a client outside private networks (an
        # accidental port forward) cannot hold this thread by trickling its headers or body.
        debug_log(f"{self.log_tag}: request from outside private networks refused", self.log_tag)
        self.command, self.request_version, self.requestline = "GET", self.protocol_version, ""
        self.close_connection = True
        try:
            self._json(403, {"error": "forbidden"})
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            # Swallow a little of what was sent, bounded, so closing does not reset the connection
            # before the client has read the answer.
            self.connection.settimeout(0.5)
            self.connection.recv(65536)
        except (OSError, ValueError):
            pass

    def log_message(self, format, *args) -> None:  # noqa: A002 - request lines never reach the console
        return

    # -- responses -------------------------------------------------------------

    def _send(self, status: int, body: bytes, content_type: str, *, api_response: bool, cache: str = "no-cache",
              encoding: Optional[str] = None, varies: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if api_response else cache)
        if encoding:
            self.send_header("Content-Encoding", encoding)
        if varies:
            self.send_header("Vary", "Accept-Encoding")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json", api_response=True)

    # -- guards ------------------------------------------------------------------

    def _refuse_foreign(self, *, check_site: bool) -> None:
        """Refuse a request made for another host name (DNS rebinding) or, with ``check_site``, by another site."""
        why = refusal(self.headers.get("Host", ""), self.headers.get("Origin"),
                      self.headers.get("Sec-Fetch-Site") if check_site else None, host_allowed=self.host_allowed)
        if why is not None:
            debug_log(f"{self.log_tag}: refused a request with a foreign {why}", self.log_tag)
            raise Refused(403, "forbidden")

    def _require_content_type(self, path: str, octet_paths: Iterable[str]) -> None:
        """A POST carries JSON, or raw bytes on ``octet_paths``: neither can come from a form on another site."""
        if self.command != "POST":
            return
        declared = self.headers.get("Content-Type")
        if path in octet_paths:
            if self._raw_body and not declares(declared, "application/octet-stream"):
                raise Refused(415, "octet_stream_required")
        elif (self._raw_body or path == "/api/pair") and not declares(declared, "application/json"):
            raise Refused(415, "json_required")

    def _bytes(self) -> bytes:
        """The raw body of an octet-stream route."""
        if self._body_error is not None:
            raise self._body_error
        return self._raw_body

    def _pair(self) -> None:
        body = self._body()
        result = self.store.complete_pairing(body.get("code"), body.get("name"))
        if result is None:
            raise Refused(403, "bad_code")
        self._json(200, {"token": result.token, "device_id": result.device_id})

    def _handle(self) -> None:
        raise NotImplementedError

    # -- request parts -----------------------------------------------------------

    def _limit(self, path: str) -> int:
        """The largest body ``path`` takes; more than ``MAX_BODY_BYTES`` only from a paired device."""
        return MAX_BODY_BYTES

    def _read_raw_body(self) -> None:
        """Read the whole body up front: answering with unread data in the socket resets the
        connection on Windows, and the client would never see the status."""
        self._raw_body, self._body_error = b"", None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._body_error = Refused(400, "bad_length")
            self.close_connection = True
            return
        limit = self._limit(urlsplit(self.path).path)
        if limit > MAX_BODY_BYTES and length > MAX_BODY_BYTES and not self._may_send_large():
            # Only a paired device on a private network may make the server hold megabytes.
            self._body_error = Refused(401, "unpaired")
            self.close_connection = True
            return
        if length > limit:
            self._body_error = Refused(413, "too_large")
            remaining = min(length, limit + DRAIN_LIMIT_BYTES)
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            self.close_connection = True
            return
        if length > 0:
            self._raw_body = self.rfile.read(length)

    def _may_send_large(self) -> bool:
        header = self.headers.get("Authorization") or ""
        token = header[7:].strip() if header.startswith("Bearer ") else ""
        return self.store.authenticate(token) is not None

    def _client_gone(self) -> bool:
        """Whether the client has hung up (an abandoned request is not run). Reads nothing the request
        still needs: the whole body was read before the route ran."""
        connection = self.connection
        try:
            if not select.select([connection], [], [], 0)[0]:
                return False
            if isinstance(connection, ssl.SSLSocket):
                return connection.recv(1) == b""
            return connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _body(self) -> dict:
        if self._body_error is not None:
            raise self._body_error
        if not self._raw_body:
            return {}
        if not declares(self.headers.get("Content-Type"), "application/json"):
            raise Refused(415, "json_required")
        try:
            data = json.loads(self._raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise Refused(400, "bad_json")
        if not isinstance(data, dict):
            raise Refused(400, "bad_json")
        return data

    def _device(self):
        header = self.headers.get("Authorization") or ""
        token = header[7:].strip() if header.startswith("Bearer ") else ""
        device = self.store.authenticate(token)
        if device is None:
            if token:
                debug_log(f"{self.log_tag}: unknown device token refused", self.log_tag)
            raise Refused(401, "unpaired")
        return device

    def _run(self) -> None:
        try:
            self._read_raw_body()
            self._handle()
        except Refused as refused:
            self._json(refused.status, {"error": refused.error})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ssl.SSLError):
            pass
        except Exception as exc:
            debug_log(f"{self.log_tag}: request failed: {type(exc).__name__}", self.log_tag)
            try:
                self._json(500, {"error": "internal"})
            except Exception:
                pass

    do_GET = do_POST = do_PATCH = do_DELETE = do_HEAD = _run
