"""One reusable connection, no redirects, retries, provider SDK or ambient proxy credentials."""
from __future__ import annotations

import http.client
import json
import select
import ssl
import threading
import time
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urlsplit

from ..api_connection import valid_key
from ..llm.errors import RequestCancelled
from ..llm.backend import StreamError, _connect, _stream_json, _StreamMessage, _watch_request

MAX_BYTES = 1024 * 1024
# Routers can drop a quiet connection without telling either end.
MAX_IDLE_SEC = 50.0
_ERRORS = {400: "tools_unsupported", 401: "bad_key", 402: "no_credit", 403: "bad_key",
           404: "model_unavailable", 408: "timeout", 422: "tools_unsupported", 429: "rate_limit",
           504: "timeout"}


@dataclass
class Response:
    error: str = ""
    message: dict = field(default_factory=dict, repr=False)
    usage: dict[str, int] = field(default_factory=dict)


def _read(response: http.client.HTTPResponse) -> Response:
    """Only a complete choice zero and end marker can authorise a batch of actions."""
    if response.status != 200:
        if 300 <= response.status < 400:
            return Response("redirect")
        return Response(_ERRORS.get(response.status, "service_unavailable"))
    if response.length is not None and response.length > MAX_BYTES:
        return Response("too_large")
    remaining = MAX_BYTES
    message = _StreamMessage()
    finish = None
    usage = {}
    while True:
        line = response.readline(remaining + 1)
        remaining -= len(line)
        if remaining < 0:
            return Response("too_large")
        if not line:
            return Response("disconnected")
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if payload == b"[DONE]":
            break
        frame = _stream_json(payload)
        if not isinstance(frame, dict) or "error" in frame or not isinstance(frame.get("choices"), list):
            return Response("invalid_response")
        counts = frame.get("usage")
        if isinstance(counts, dict):
            usage = {name: counts[name] for name in ("prompt_tokens", "completion_tokens", "total_tokens")
                     if type(counts.get(name)) is int and 0 <= counts[name] < 2**63}
        for choice in frame["choices"]:
            if choice.get("index", 0) != 0:
                continue
            if finish is not None:
                return Response("invalid_response")
            for _ in message.add(choice.get("delta", {})):
                pass
            finish = choice.get("finish_reason")

    # Consume the final blank line and HTTP framing before reusing the connection.
    if response.chunked or response.length is not None:
        if len(response.read(remaining + 1)) > remaining:
            return Response("too_large")
        if response.length:
            return Response("disconnected")
    assembled = message.finish()
    calls = assembled.get("tool_calls", [])
    if finish != "stop" and not (calls and finish == "tool_calls"):
        return Response("invalid_response")
    if any(not call.get("id", "").strip() for call in calls):
        return Response("invalid_response")
    return Response(message=assembled, usage=usage)


def _answer(content: str) -> dict | None:
    """Normalise a complete final message before the shared broker validates it."""
    text = content.strip()
    fenced_json = False
    if text.startswith("```"):
        first, _, rest = text.partition("\n")
        body, _, last = rest.rpartition("\n")
        if last.strip() != "```" or "```" in body:
            return None
        fenced_json = first[3:].strip().lower() == "json"
        text = body.strip()
    if not text:
        return None
    if fenced_json or text.startswith(("{", "[", '"')):
        try:
            answer = _stream_json(text)
        except (ValueError, StreamError, RecursionError):
            return None
        if isinstance(answer, dict) and isinstance(answer.get("reply"), str):
            return answer
        return None
    return {"status": "completed", "reply": text}


class Transport:
    """Only the HTTP worker holds the socket during a POST. The pool owns idle sockets only."""

    def __init__(self, read_key: Callable[[str], str]):
        self._read_key = read_key
        self._lock = threading.Lock()
        self._idle = None
        self._origin = None
        self._idle_since = 0.0
        self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
            if self._idle:
                self._idle.close()
                self._idle = None

    def _take(self, url, cancel, deadline):
        with self._lock:
            conn, self._idle = self._idle, None
            if self._closed:
                raise OSError
        if conn:
            # A peer may close an idle keep-alive. Discard it before sending any bytes.
            if (self._origin == (url.scheme, url.netloc) and time.monotonic() - self._idle_since < MAX_IDLE_SEC
                    and not select.select([conn.sock], [], [], 0)[0]):
                return conn
            conn.close()
        secure = url.scheme == "https"
        cls = http.client.HTTPSConnection if secure else http.client.HTTPConnection
        conn = cls(url.netloc)
        conn.auto_open = False
        conn.set_debuglevel(0)
        sock = _connect(conn.host, conn.port, cancel, deadline)
        try:
            if secure:
                sock = ssl.create_default_context().wrap_socket(
                    sock, server_hostname=conn.host, do_handshake_on_connect=False)
            conn.sock = sock
            return conn
        except Exception:
            sock.close()
            raise

    def post(self, address: str, payload: dict, cancelled: threading.Event, deadline: float) -> Response:
        """No exception, header, provider error body or raw response crosses the worker boundary."""
        try:
            return self._post(address, payload, cancelled, deadline)
        except RequestCancelled:
            return Response("cancelled")
        except TimeoutError:
            return Response("timeout")
        except (OSError, http.client.HTTPException):
            return Response("timeout" if time.monotonic() >= deadline else "unreachable")
        except (StreamError, ValueError, TypeError, RecursionError, AttributeError):
            return Response("invalid_response")
        except Exception:
            return Response("service_unavailable")

    def _post(self, address, payload, cancelled, deadline):
        url = urlsplit(address)
        body = json.dumps(payload, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()
        conn = self._take(url, cancelled, deadline)
        finished = threading.Event()
        watcher = threading.Thread(target=_watch_request, args=(conn.sock, finished, cancelled, deadline),
                                   name="api-stop", daemon=True)
        watcher.start()
        reuse = False
        try:
            conn.sock.settimeout(max(0.001, deadline - time.monotonic()))
            if isinstance(conn.sock, ssl.SSLSocket):
                conn.sock.do_handshake()
            key = self._read_key(address)
            if not valid_key(key):
                return Response("missing_key")
            if cancelled.is_set() or time.monotonic() >= deadline:
                return Response("timeout")
            conn.request("POST", url.path + "/chat/completions", body, {
                "Content-Type": "application/json", "Accept": "text/event-stream", "Authorization": "Bearer " + key})
            with conn.getresponse() as response:
                result = _read(response)
                if result.error:
                    return result
                if not result.message.get("tool_calls"):
                    answer = _answer(result.message["content"])
                    if answer is None:
                        return Response("no_answer", usage=result.usage)
                    if len(key) >= 16 and key in answer["reply"]:
                        return Response("invalid_response", usage=result.usage)
                    result.message["content"] = answer
                if len(key) >= 16 and key in json.dumps(result.message, ensure_ascii=False):
                    return Response("invalid_response", usage=result.usage)
                reuse = not response.will_close and response.isclosed()
                return result
        finally:
            finished.set()
            watcher.join()
            with self._lock:
                if (reuse and not self._closed and not cancelled.is_set() and time.monotonic() < deadline
                        and conn.sock is not None and self._idle is None):
                    self._idle = conn
                    self._idle_since = time.monotonic()
                    self._origin = (url.scheme, url.netloc)
                else:
                    conn.close()
