"""Provider-agnostic LLM backend interface.

Every supported local LLM runtime (Ollama, and OpenAI-compatible
servers like LM Studio / oMLX) implements this ABC. Callers obtain an instance via
``jarvis.llm.get_llm_backend(settings)`` and never construct backends
directly so the chosen runtime can swap based on user config.

The object interface also provides streamed chat events and a per-request
Stop signal for chat and direct calls.
"""

from __future__ import annotations

import http.client
import json
import select
import socket
import ssl
import threading
import time
from abc import ABC, abstractmethod
from contextlib import closing, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable, Dict, Generator, Iterator, List, Optional
from urllib.parse import urlsplit

import requests

from ..debug import debug_log
from .errors import RequestCancelled

# Bound by reply.cancellation.cancel_scope, including model calls inside tools and memory lookups.
request_cancel: ContextVar[Optional[threading.Event]] = ContextVar("jarvis_request_cancel", default=None)


# Fields allowed per message ``role`` in the OpenAI Chat Completions schema.
# Any field outside this set (e.g. engine-internal annotations like
# ``tool_name``, ``tool_failed``, ``_is_context_injected``) MUST be
# stripped before the message reaches the wire, because strict servers
# (llama.cpp, vLLM, etc.) reject unknown fields with 400.
_ALLOWED_FIELDS_BY_ROLE: Dict[str, set[str]] = {
    "system": {"role", "content", "name"},
    "user": {"role", "content", "name"},
    "assistant": {"role", "content", "tool_calls", "name", "reasoning_content"},
    "tool": {"role", "tool_call_id", "content"},
}


def strip_nonstandard_message_fields(
    messages: List[Dict[str, Any]],
    keep: frozenset = frozenset(),
) -> List[Dict[str, Any]]:
    """Return a new list of messages with fields not in the OpenAI Chat
    Completions schema removed.

    The reply engine annotates some messages with internal fields it
    uses for duplicate detection and carry-over logic (``tool_name``,
    ``tool_failed`` on tool messages, ``_is_context_injected`` on
    system messages).  These must be stripped before the payload is
    serialised because strict servers (e.g. llama.cpp serving Gemma-4)
    reject unknown fields with a 400 ``Invalid 'messages'`` error.

    Each message retains only the fields allowed for its ``role``;
    messages whose role is not in the known set are returned as-is
    (empty dict fallback) so future roles (``developer``, ``function``)
    are not silently dropped. ``keep`` names extra fields a backend's
    native shape accepts on every known role (Ollama: ``images``).
    """
    allowed = _ALLOWED_FIELDS_BY_ROLE.get
    cleaned: List[Dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "")
        fields = allowed(role)
        if fields is not None:
            cleaned.append({k: v for k, v in msg.items() if k in fields or k in keep})
        else:
            # Unknown role — keep all fields rather than risk dropping
            # functionality the caller depends on.
            cleaned.append(dict(msg))
    return cleaned


class ToolsNotSupportedError(Exception):
    """Raised when a backend rejects the ``tools`` parameter.

    For Ollama this corresponds to the HTTP 400 the server returns when
    the loaded model does not declare native tool-calling support; the
    reply engine catches this and falls back to text-based tool calls
    in the same turn.
    """

    pass


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class ToolCall:
    call: Dict[str, Any]


@dataclass(frozen=True)
class ChatEnd:
    response: Dict[str, Any]


ChatEvent = TextDelta | ToolCall | ChatEnd


class StreamError(Exception):
    """The server failed to produce a complete, valid chat stream."""


_STOP_POLL_SEC = 0.025


def _check_request(cancel: Optional[threading.Event], deadline: float) -> None:
    if cancel is not None and cancel.is_set():
        debug_log("LLM request cancelled", "llm")
        raise RequestCancelled()
    if time.monotonic() >= deadline:
        raise requests.Timeout("LLM request timed out")


def _connect(host: str, port: int, cancel: Optional[threading.Event], deadline: float) -> socket.socket:
    """Wait for TCP in short intervals so even a pending Windows connect can be stopped."""
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for family, kind, proto, _, address in addresses:
        _check_request(cancel, deadline)
        try:
            sock = socket.socket(family, kind, proto)
        except OSError:
            continue
        try:
            sock.setblocking(False)
            try:
                sock.connect(address)
            except BlockingIOError:
                while True:
                    _check_request(cancel, deadline)
                    _, ready, failed = select.select([], [sock], [sock], _STOP_POLL_SEC)
                    if ready or failed:
                        break
                error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if error:
                    raise OSError(error, "Could not connect to model server")
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(max(0, deadline - time.monotonic()))
            return sock
        except OSError:
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise requests.ConnectionError("Could not connect to model server")


def _watch_request(sock: socket.socket, finished: threading.Event,
                   cancel: Optional[threading.Event], deadline: float) -> None:
    """Interrupt a blocked read, including before headers or while the consumer is paused."""
    while not finished.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (cancel is not None and cancel.is_set()):
            # HTTPResponse holds a file reference even after HTTPConnection has forgotten the
            # socket. Shutdown wakes POSIX reads. Windows also needs the handle closed to wake
            # a timed read. Detach transfers ownership so cleanup cannot close a reused handle.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                handle = sock.detach()
                if handle != -1:
                    socket.close(handle)
            except OSError:
                pass
            return
        finished.wait(min(_STOP_POLL_SEC, remaining) if cancel is not None else remaining)


@contextmanager
def _post(url: str, payload: Dict[str, Any], headers: Dict[str, str],
          cancel: Optional[threading.Event], deadline: float) -> Iterator[http.client.HTTPResponse]:
    """One request on the caller's thread. Only the deadline and Stop watcher run separately."""
    _check_request(cancel, deadline)
    target = urlsplit(url)
    if target.scheme not in {"http", "https"} or not target.hostname:
        raise requests.ConnectionError("Invalid LLM address")
    context = ssl.create_default_context() if target.scheme == "https" else None
    if context is not None:
        connection = http.client.HTTPSConnection(target.hostname, target.port, context=context)
    else:
        connection = http.client.HTTPConnection(target.hostname, target.port)
    path = target.path + ("?" + target.query if target.query else "")
    body = json.dumps(payload, allow_nan=False).encode("utf-8")
    _check_request(cancel, deadline)
    finished = threading.Event()
    try:
        connection.sock = _connect(connection.host, connection.port, cancel, deadline)
        if context is not None:
            connection.sock = context.wrap_socket(connection.sock, server_hostname=connection.host,
                                                  do_handshake_on_connect=False)
        _check_request(cancel, deadline)
        watcher = threading.Thread(target=_watch_request, args=(connection.sock, finished, cancel, deadline),
                                   name="llm-request-watch", daemon=True)
        watcher.start()
        try:
            if context is not None:
                connection.sock.do_handshake()
            _check_request(cancel, deadline)
            connection.request("POST", path, body=body, headers=headers)
            with connection.getresponse() as response:
                if response.status == 400 and payload.get("tools"):
                    raise ToolsNotSupportedError("Model rejected native tools (HTTP 400)")
                if response.status != 200:
                    status = requests.Response()
                    status.status_code = response.status
                    raise requests.HTTPError(f"LLM HTTP error (status {response.status})", response=status)
                yield response
        finally:
            finished.set()
            watcher.join()
    except Exception as exc:
        # An interrupted socket can surface as EOF, a protocol error or a failed read.
        _check_request(cancel, deadline)
        if isinstance(exc, requests.RequestException):
            raise
        if isinstance(exc, TimeoutError):
            raise requests.Timeout("LLM request timed out") from None
        if isinstance(exc, (OSError, http.client.HTTPException)):
            raise requests.ConnectionError(type(exc).__name__) from None
        if isinstance(exc, (ValueError, RecursionError)):
            raise StreamError("Invalid model response") from None
        raise
    finally:
        connection.close()
    _check_request(cancel, deadline)


def _stream_json(data: bytes | str) -> Any:
    """Use strict UTF-8 and JSON, including for a tool's encoded arguments."""
    def invalid_number(value: str) -> None:
        raise StreamError("Invalid JSON number")

    text = data.decode("utf-8") if isinstance(data, bytes) else data
    return json.loads(text, parse_constant=invalid_number)


class _StreamMessage:
    """Collect only visible content, separate reasoning and complete native tool calls."""

    def __init__(self) -> None:
        self.parts: Dict[str, List[str]] = {"content": []}
        self.calls: Dict[int, Dict[str, Any]] = {}

    def add(self, message: Dict[str, Any]) -> Iterator[TextDelta]:
        if not isinstance(message, dict) or message.get("role") not in (None, "", "assistant"):
            raise StreamError("Invalid message")
        for field in ("content", "thinking", "reasoning_content"):
            value = message.get(field)
            if value is not None:
                if not isinstance(value, str):
                    raise StreamError("Invalid message field")
                self.parts.setdefault(field, []).append(value)
        calls = message.get("tool_calls")
        if calls is not None:
            if not isinstance(calls, list):
                raise StreamError("Invalid tool calls")
            for position, call in enumerate(calls):
                self._add_call(position, call)
        if message.get("content"):
            yield TextDelta(message["content"])

    def _add_call(self, position: int, delta: Dict[str, Any]) -> None:
        if not isinstance(delta, dict) or not isinstance(delta.get("function", {}), dict):
            raise StreamError("Invalid tool call")
        function = delta.get("function", {})
        arguments = function.get("arguments")
        # Ollama also sends complete, unindexed calls in separate messages.
        default = len(self.calls) if isinstance(arguments, dict) and function.get("name") else position
        index = delta.get("index", function.get("index", default))
        if type(index) is not int or index < 0:
            raise StreamError("Invalid tool index")
        call = self.calls.setdefault(index, {"function": {}})
        target = call["function"]
        if "type" in delta:
            if delta["type"] != "function":
                raise StreamError("Invalid tool type")
            call["type"] = "function"
        for source, dest, key in ((delta, call, "id"), (function, target, "name")):
            value = source.get(key)
            if value is not None:
                if not isinstance(value, str):
                    raise StreamError("Invalid tool field")
                dest[key] = dest.get(key, "") + value
        if isinstance(arguments, dict) and "arguments" not in target:
            target["arguments"] = arguments
        elif isinstance(arguments, str) and isinstance(target.get("arguments", []), list):
            target.setdefault("arguments", []).append(arguments)
        elif arguments is not None:
            raise StreamError("Invalid tool arguments")

    def finish(self) -> Dict[str, Any]:
        message = {"role": "assistant", **{key: "".join(parts) for key, parts in self.parts.items()}}
        if self.calls:
            calls = [self.calls[index] for index in sorted(self.calls)]
            for call in calls:
                function = call["function"]
                arguments = function.get("arguments")
                if isinstance(arguments, list):
                    arguments = _stream_json("".join(arguments))
                if not function.get("name", "").strip() or not isinstance(arguments, dict):
                    raise StreamError("Incomplete tool call")
                function["arguments"] = arguments
            message["tool_calls"] = calls
        return message


class LLMBackend(ABC):
    """Common interface for local LLM runtimes.

    Implementations are responsible for translating the calls below
    into their native HTTP shape (Ollama ``/api/chat``, OpenAI
    ``/chat/completions``) and for
    normalising responses into the formats described per-method.
    """

    _chat_url: str

    def _headers(self) -> Dict[str, str]:
        return {"Content-Type": "application/json"}

    def _post_json(self, url: str, payload: Dict[str, Any], timeout_sec: float,
                   cancel: Optional[threading.Event] = None) -> Dict[str, Any]:
        if cancel is None:
            cancel = request_cancel.get()
        if cancel is None:
            resp = requests.post(url, json=payload, headers=self._headers(), timeout=timeout_sec)
            resp.raise_for_status()
            return resp.json()
        with _post(url, payload, self._headers(), cancel, time.monotonic() + timeout_sec) as response:
            return json.load(response)

    @abstractmethod
    def direct(
        self,
        chat_model: str,
        system_prompt: str,
        user_content: str,
        timeout_sec: float = 10.0,
        thinking: bool = False,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        *,
        cancel: Optional[threading.Event] = None,
    ) -> Optional[str]:
        """Return the single answer or None for empty content or failure.

        With a Stop signal, cancellation, timeout and connection errors propagate.
        Pass ``max_tokens`` to cap generation on classification tasks.
        """

    @abstractmethod
    def streaming(
        self,
        chat_model: str,
        system_prompt: str,
        user_content: str,
        on_token: Optional[Callable[[str], None]] = None,
        timeout_sec: float = 30.0,
        thinking: bool = False,
    ) -> Optional[str]:
        """Streaming variant; ``on_token`` is invoked once per chunk.
        Returns the concatenated full text, or ``None`` if no content
        was produced."""

    def supports_images(self, chat_model: str) -> bool:
        """Whether ``chat_model`` can see images on chat messages. Backends
        that cannot tell say no, so images are never sent to a model that
        would reject or ignore them."""
        return False

    @abstractmethod
    def chat(
        self,
        chat_model: str,
        messages: List[Dict[str, Any]],
        timeout_sec: float = 30.0,
        extra_options: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        thinking: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Arbitrary-messages chat. Returns the raw response dict so the
        caller (today: the reply engine) can inspect both content and
        ``tool_calls``. Raises :class:`ToolsNotSupportedError` when the
        model rejects the ``tools`` parameter so the caller can fall
        back to text-based tool calling without losing the turn."""

    @abstractmethod
    def _chat_payload(self, chat_model, messages, extra_options, tools, thinking) -> Dict[str, Any]:
        """Build the provider's chat body, including its generation and residency options."""

    @abstractmethod
    def _read_chat_stream(self, response: http.client.HTTPResponse) -> Iterator[TextDelta | ChatEnd]:
        """Parse provider frames and end only on the protocol's completion marker."""

    def stream_chat(
        self,
        chat_model: str,
        messages: List[Dict[str, Any]],
        *,
        cancel: Optional[threading.Event] = None,
        timeout_sec: float = 30.0,
        extra_options: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        thinking: bool = False,
    ) -> Generator[ChatEvent, None, None]:
        """Yield visible text, complete tool calls and a final response. Close when leaving early."""
        deadline = time.monotonic() + timeout_sec
        _check_request(cancel, deadline)
        payload = self._chat_payload(chat_model, messages, extra_options, tools, thinking)
        payload["stream"] = True
        with _post(self._chat_url, payload, self._headers(), cancel, deadline) as response:
            for event in self._read_chat_stream(response):
                if isinstance(event, ChatEnd):
                    break
                _check_request(cancel, deadline)
                yield event
                _check_request(cancel, deadline)
            else:
                raise StreamError("Model stream ended before completion")

        for call in event.response["message"].get("tool_calls", []):
            # Consumers can prepare arguments for execution without changing the final answer.
            tool = ToolCall(deepcopy(call))
            _check_request(cancel, deadline)
            yield tool
        _check_request(cancel, deadline)
        yield event

    def chat_cancellable(
        self,
        chat_model: str,
        messages: List[Dict[str, Any]],
        cancel: threading.Event,
        timeout_sec: float = 30.0,
        extra_options: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        thinking: bool = False,
        on_text: Optional[Callable[[str], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Consume the stream with the return value and failure policy of chat.

        ``on_text`` receives each visible piece as it arrives, on this thread, before the outcome is known."""
        try:
            with closing(self.stream_chat(chat_model, messages, cancel=cancel, timeout_sec=timeout_sec,
                                          extra_options=extra_options, tools=tools, thinking=thinking)) as events:
                for event in events:
                    if isinstance(event, ChatEnd):
                        return event.response
                    if on_text is not None and isinstance(event, TextDelta):
                        on_text(event.text)
        except requests.Timeout:
            print(f"  ⏱️ LLM request timed out (configured timeout: {timeout_sec:g}s)", flush=True)
        except requests.ConnectionError:
            print("  ❌ LLM connection error", flush=True)
            raise
        except requests.HTTPError as exc:
            print(f"  ❌ LLM HTTP error (status {exc.response.status_code})", flush=True)
        except StreamError:
            debug_log("Incomplete or invalid model stream", "llm")
        return None

    @abstractmethod
    def embed(
        self,
        text: str,
        model: str,
        timeout_sec: float = 15.0,
    ) -> Optional[List[float]]:
        """Embed ``text`` with ``model``. Returns the float vector or
        ``None`` on error / unsupported. Backends without an embedding
        endpoint (e.g. some oMLX builds) may always return ``None`` —
        memory routing will then fall back per the embeddings config."""

    @abstractmethod
    def list_models(self, timeout_sec: float = 5.0) -> List[str]:
        """List the model names the runtime currently has loaded /
        available locally. Returns an empty list on error or when the
        runtime exposes no listing endpoint."""

    def warm_up(
        self,
        model: str,
        timeout_sec: float = 60.0,
    ) -> bool:
        """Page ``model`` into the runtime's resident memory ahead of the
        first real request. Default implementation is a no-op suitable for
        runtimes without per-call model unloading (OpenAI-compatible servers
        keep models warm at server load time). Backends that benefit from
        explicit warmup (e.g. Ollama, which unloads after ``keep_alive``)
        override to perform the runtime-specific ping."""
        return True

    def release(self, model: str, timeout_sec: float = 5.0) -> bool:
        """Unload ``model`` from the runtime's resident memory if it is
        loaded now, without loading it first. Returns True when the runtime
        unloaded it. Default implementation is a no-op for runtimes that
        manage residency themselves (OpenAI-compatible servers)."""
        return False
