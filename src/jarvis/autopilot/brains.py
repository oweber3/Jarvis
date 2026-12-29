"""The model that looks and decides for Autopilot: one on this PC, or a cloud model the user allowed.

A *brain* answers one message with text. It has its own model and effort, apart from the ones Jarvis replies with, and
is warm before the first request: Claude and Codex keep one session of their own open, isolated like those of the reply
bridges and without any tool, so nothing but Jarvis can act on an answer. A failure is said as it is; another model or
provider never stands in. See ``autopilot.spec.md``, Brains.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from ..debug import debug_log
from ..llm.errors import RequestCancelled

LOCAL, CODEX, CLAUDE, API = "local", "codex", "claude", "api"
FOLLOW = "follow"                 # the brain of the active reply mode
CHOICES = (FOLLOW, LOCAL, CODEX, CLAUDE, API)
NAMES = {CODEX: "Codex", CLAUDE: "Claude"}

ANSWER_TIMEOUT_SEC = 60.0
START_TIMEOUT_SEC = 20.0
# Every message is complete on its own, so a session is replaced before old screens make it slow. The next one is
# opened a little earlier, so nobody waits for it.
MAX_TURNS = 10
SPARE_AT = 7
MAX_TOKENS = 1500                 # room for a local model that reasons although asked not to
_POLL_SEC = 0.05
_INTERRUPTED_SEC = 2.0


class BrainError(Exception):
    """The brain cannot be used, or gave no answer; the message says why in plain words."""


def first_object(text: str) -> Any:
    """The first complete JSON object in ``text``, or ``None``."""
    start = (text or "").find("{")
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[start:])[0]
    except ValueError:
        return None


def _check(cancel: Any) -> None:
    if cancel is not None and cancel.is_set():
        raise RequestCancelled()


# -- a chat server ------------------------------------------------------------------------------------------------

class ChatBrain:
    """A model behind Jarvis's own chat backend: Ollama, an OpenAI-compatible server or the API connection."""

    def __init__(self, backend: Any, model: str, *, name: str = "", structured: bool = False,
                 effort: str = "", sees_images: Optional[bool] = None):
        self.name = name
        self._backend, self._model, self._structured, self._effort = backend, model, structured, effort
        self._sees = sees_images
        self._warm_at = float("-inf")

    @property
    def sees_images(self) -> bool:
        return self._backend.supports_images(self._model) if self._sees is None else self._sees

    def check(self) -> None:
        if not self._model:
            raise BrainError("no chat model is chosen in Settings")

    def prepare(self, system: str) -> None:
        """Page in a local model without a screen or user text. A recent probe covers further speech."""
        now = time.monotonic()
        if self.name or now - self._warm_at < 60:
            return
        self._warm_at = now

        def warm():
            try:
                self._backend.warm_up(self._model, timeout_sec=START_TIMEOUT_SEC)
            except Exception as exc:
                debug_log(f"local warm-up unavailable ({type(exc).__name__})", "autopilot")

        threading.Thread(target=warm, name="autopilot-warm", daemon=True).start()

    def ask(self, system: str, text: str, *, image: Optional[str] = None, cancel: Any = None,
            schema: Optional[dict] = None, unusable: Optional[str] = None, again: str = "") -> str:
        user: dict = {"role": "user", "content": text}
        if image and self.sees_images:
            from ..llm.openai_compatible import OpenAICompatibleBackend
            if isinstance(self._backend, OpenAICompatibleBackend):
                user["content"] = [{"type": "text", "text": text},
                                   {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}}]
            else:
                user["images"] = [image]
        messages = [{"role": "system", "content": system}, user]
        if unusable is not None:
            messages += [{"role": "assistant", "content": unusable}, {"role": "user", "content": again}]
        options: dict = {"max_tokens": MAX_TOKENS, "temperature": 0}
        if self._effort:
            options["reasoning_effort"] = self._effort
        if schema and self._structured:
            answer = self._chat(messages, cancel, {**options, "format": schema})
            if answer:
                return answer
            # Some models (gpt-oss) give nothing at all when held to a schema; the instructions alone do for them.
            self._structured = False
            debug_log("no answer under a schema; asking without one", "autopilot")
        return self._chat(messages, cancel, options)

    def _chat(self, messages: list, cancel: Any, options: dict) -> str:
        try:
            response = self._backend.chat_cancellable(self._model, messages, cancel, timeout_sec=ANSWER_TIMEOUT_SEC,
                                                      extra_options=options, thinking=False)
        except (requests.Timeout, TimeoutError):
            raise BrainError("The model took too long to answer.") from None
        except (requests.ConnectionError, ConnectionError):
            raise BrainError("I cannot connect to the model. Check that its server is running.") from None
        if response is None:
            raise BrainError("The model did not return an answer. Check its connection and sign-in.")
        return (response.get("message") or {}).get("content") or ""

    def close(self) -> None:
        """Nothing of its own to stop."""


# -- sessions of a cloud runtime ----------------------------------------------------------------------------------

class _Opening:
    """A session being opened on its own thread."""

    def __init__(self, open_session: Callable[[], Any]):
        self._session: Any = None
        self._error: Optional[BaseException] = None
        self._abandoned = False
        self._lock = threading.Lock()
        self._done = threading.Event()

        def work() -> None:
            session = error = None
            try:
                session = open_session()
            except BaseException as exc:  # noqa: BLE001 - raised again where the session is needed
                error = exc
            with self._lock:
                self._session, self._error = session, error
                abandoned = self._abandoned
                self._done.set()
            if abandoned and session is not None:
                session.close()

        threading.Thread(target=work, daemon=True, name="autopilot-brain").start()

    def get(self, cancel: Any = None, timeout: float = START_TIMEOUT_SEC) -> Any:
        deadline = time.monotonic() + timeout
        while not self._done.wait(_POLL_SEC):
            _check(cancel)
            if time.monotonic() >= deadline:
                raise BrainError("it took too long to start")
        if self._error is not None:
            raise self._error
        return self._session

    def abandon(self) -> None:
        """Close the session once it is there. Never blocks for one that is still starting."""
        with self._lock:
            self._abandoned = True
            session = self._session if self._done.is_set() else None
        if session is not None:
            threading.Thread(target=session.close, daemon=True, name="autopilot-brain-close").start()


class SessionBrain:
    """Keeps one session of a cloud runtime open and replaces it before it grows slow. ``_open(system)`` returns an
    object with ``turns``, ``usable``, ``ask`` and ``close``."""

    name = ""
    sees_images = True

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._asking = threading.Lock()
        self._system: Optional[str] = None
        self._current: Optional[_Opening] = None
        self._spare: Optional[_Opening] = None
        self._closed = False

    def check(self) -> None:
        raise NotImplementedError

    def _open(self, system: str) -> Any:
        raise NotImplementedError

    def _begin(self, system: str) -> _Opening:
        return _Opening(lambda: self._open(system))

    def prepare(self, system: str) -> None:
        """Open a session for ``system`` in the background, unless there is one."""
        with self._lock:
            if self._closed:
                return
            if system != self._system:
                self._drop()
                self._system = system
            if self._current is None:
                self._current = self._begin(system)

    def _drop(self) -> None:
        for opening in (self._current, self._spare):
            if opening is not None:
                opening.abandon()
        self._current = self._spare = None

    def _retire(self, opening: _Opening) -> None:
        with self._lock:
            opening.abandon()
            if self._current is opening:
                self._current, self._spare = self._spare, None

    def ask(self, system: str, text: str, *, image: Optional[str] = None, cancel: Any = None,
            schema: Optional[dict] = None, unusable: Optional[str] = None, again: str = "") -> str:
        with self._asking:
            for attempt in (1, 2):
                _check(cancel)
                with self._lock:
                    if self._closed:
                        raise RequestCancelled()
                    self.prepare(system)
                    opening = self._current
                try:
                    session = opening.get(cancel)
                    if not session.usable:
                        raise BrainError("its session ended")
                except RequestCancelled:
                    raise  # still starting: it serves the next request
                except BaseException:
                    self._retire(opening)
                    if attempt == 2:
                        raise
                    continue
                # A session that has not seen the first answer to correct gets the whole message again.
                message = text if unusable is None else f"{text}\n\n{again}"
                try:
                    _check(cancel)
                    if self._closed:
                        raise RequestCancelled()
                    answer = session.ask(message, image, cancel)
                except RequestCancelled:
                    if not session.usable:
                        self._retire(opening)
                    raise
                except BaseException:
                    self._retire(opening)
                    raise
                with self._lock:
                    if session.turns >= MAX_TURNS:
                        self._retire(opening)
                    elif session.turns >= SPARE_AT and self._spare is None and not self._closed:
                        self._spare = self._begin(system)
                return answer
        raise BrainError("it gave no answer")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._drop()


def _runtime_dir() -> Path:
    """The dedicated working directory of Autopilot's cloud sessions."""
    from ..config import default_config_path
    directory = default_config_path().parent / "autopilot_runtime"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


# -- Claude -------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Image:
    data: str
    mime_type: str = "image/jpeg"


class _ClaudeTalk:
    def __init__(self, session: Any):
        self._session = session
        self.turns = 0
        self._busy = False
        self._failed = False

    @property
    def usable(self) -> bool:
        return not self._failed and self._session.alive

    def ready(self, timeout: float) -> None:
        """Wait until the CLI has answered its handshake."""
        wanted = self._session.send_control("initialize")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            event = self._session.poll_event(_POLL_SEC)
            if event is None:
                continue
            if event["kind"] == "closed":
                raise BrainError("Claude Code stopped while starting")
            if event["kind"] == "control_request":
                self._session.respond_error(event["request_id"], "not available")
            if event["kind"] == "control_response" and event["request_id"] == wanted:
                if event["response"].get("subtype") == "error":
                    raise BrainError("Claude Code refused to start")
                return
        raise BrainError("Claude Code took too long to start")

    def _settle(self, cancel: Any, timeout: float) -> bool:
        """Read to the end of the turn before this one; its answer was already taken or is not wanted."""
        deadline = time.monotonic() + timeout
        while self._busy and time.monotonic() < deadline:
            _check(cancel)
            event = self._session.poll_event(_POLL_SEC)
            if event is None:
                continue
            if event["kind"] == "closed":
                return False
            if event["kind"] == "message" and event["type"] == "result":
                self._busy = False
        return not self._busy

    def ask(self, text: str, image: Optional[str], cancel: Any) -> str:
        if not self._settle(cancel, _INTERRUPTED_SEC):
            self._failed = True
            raise BrainError("Claude did not finish its last answer")
        _check(cancel)
        self._session.send_user_text(text, [_Image(image)] if image else [])
        self.turns += 1
        self._busy = True
        answer, deadline = "", time.monotonic() + ANSWER_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                self._session.send_control("interrupt")
                raise RequestCancelled()
            event = self._session.poll_event(_POLL_SEC)
            if event is None:
                continue
            kind = event["kind"]
            if kind == "closed":
                raise BrainError("Claude Code stopped")
            if kind == "control_request":
                self._session.respond_error(event["request_id"], "not available")
                continue
            if kind != "message":
                continue
            message = event["message"]
            if event["type"] == "stream_event":
                delta = (message.get("event") or {}).get("delta") or {}
                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                    answer += delta["text"]
                    # The object is the whole answer: act on it without waiting for the end of the turn.
                    if "}" in delta["text"] and first_object(answer) is not None:
                        return answer
            elif event["type"] == "result":
                self._busy = False
                from ..claude_bridge.service import _result_status
                status, reason = _result_status(message)
                if status != "completed":
                    raise BrainError(_claude_failure(reason))
                return answer or str(message.get("result") or "")
        self._failed = True
        raise BrainError("Claude took too long to answer")

    def close(self) -> None:
        self._session.close(timeout_sec=1.0)


def _claude_failure(reason: Optional[str]) -> str:
    """What the Claude reply mode says about ``reason``, without its advice to switch the reply mode."""
    from ..claude_bridge.service import FAILURE_MESSAGES
    return FAILURE_MESSAGES.get(reason or "turn_failed", FAILURE_MESSAGES["turn_failed"])


class ClaudeBrain(SessionBrain):
    name = NAMES[CLAUDE]

    def __init__(self, cfg: Any, session_factory: Optional[Callable[[str, list], Any]] = None,
                 sign_in: Optional[Callable[[], Optional[str]]] = None):
        super().__init__()
        self._cfg = cfg
        self._factory = session_factory
        self._sign_in = sign_in

    def check(self) -> None:
        from ..claude_bridge.lifecycle import check_sign_in
        failure = self._sign_in() if self._sign_in else check_sign_in(self._cfg)
        if failure:
            raise BrainError(_claude_failure(failure))

    def _arguments(self, system: str, session_id: str) -> list:
        from ..claude_bridge.cli import SESSION_SETTINGS
        prompt = _runtime_dir() / f"instructions-{session_id}.txt"
        prompt.write_text(system, encoding="utf-8")
        args = ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--tools", "", "--strict-mcp-config",
                "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
                "--settings", json.dumps(SESSION_SETTINGS), "--no-session-persistence", "--disable-slash-commands",
                "--permission-mode", "dontAsk", "--system-prompt-file", str(prompt),
                "--model", self._cfg.autopilot_claude_model, "--session-id", session_id]
        if self._cfg.autopilot_claude_effort:
            args += ["--effort", self._cfg.autopilot_claude_effort]
        return args

    def _open(self, system: str) -> Any:
        from ..claude_bridge.cli import ClaudeCliError, ClaudeSession, resolve_executable
        session_id = str(uuid.uuid4())
        args = self._arguments(system, session_id)
        prompt = Path(args[args.index("--system-prompt-file") + 1])
        if self._factory is not None:
            session = self._factory(session_id, args)
        else:
            configured = str(getattr(self._cfg, "claude_executable", "") or "claude")
            session = ClaudeSession(resolve_executable(configured) or configured, args, session_id=session_id,
                                    cwd=_runtime_dir())
        talk = _ClaudeTalk(session)
        try:
            session.start()
            talk.ready(START_TIMEOUT_SEC)
        except ClaudeCliError as exc:
            session.close()
            raise BrainError(f"Claude Code did not start ({exc.reason})") from None
        except BaseException:
            session.close()
            raise
        finally:
            prompt.unlink(missing_ok=True)  # read by then, or never
        debug_log("Claude session ready", "autopilot")
        return talk


# -- Codex --------------------------------------------------------------------------------------------------------

class _CodexTalk:
    """One ephemeral thread. All threads share the brain's one app-server child, one turn at a time."""

    def __init__(self, brain: "CodexBrain", client: Any, thread_id: str, generation: int):
        self._brain, self._client, self._thread, self._generation = brain, client, thread_id, generation
        self.turns = 0
        self._failed = False
        self._active: Any = None         # the turn whose answer was taken before it had ended

    @property
    def usable(self) -> bool:
        return not self._failed and self._client.alive and self._client.generation == self._generation

    def ask(self, text: str, image: Optional[str], cancel: Any) -> str:
        from ..codex_bridge.app_server import AppServerError
        content: list = [{"type": "text", "text": text}]
        if image:
            content.append({"type": "image", "url": f"data:image/jpeg;base64,{image}"})
        params: dict = {"threadId": self._thread, "input": content, **self._brain.turn_options()}
        self._settle(cancel)
        _check(cancel)
        try:
            turn = (self._client.request("turn/start", params, START_TIMEOUT_SEC).get("turn") or {}).get("id")
            self._active = turn
            self.turns += 1
            return self._wait(turn, cancel)
        except AppServerError as exc:
            self._failed = True
            raise BrainError(f"Codex did not answer ({exc.reason})") from None

    def _settle(self, cancel: Any) -> None:
        """Read to the end of the turn before this one."""
        deadline = time.monotonic() + _INTERRUPTED_SEC
        while self._active is not None:
            _check(cancel)
            event = self._client.poll_event(_POLL_SEC)
            if event is not None and event["kind"] == "closed" or time.monotonic() >= deadline:
                self._failed = True
                raise BrainError("Codex did not finish its last answer")
            params = (event or {}).get("params") or {}
            if (event or {}).get("method") == "turn/completed" and (params.get("turn") or {}).get("id") == self._active:
                self._active = None

    def _wait(self, turn: Any, cancel: Any) -> str:
        answer, deadline = "", time.monotonic() + ANSWER_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                self._interrupt(turn)
                raise RequestCancelled()
            event = self._client.poll_event(_POLL_SEC)
            if event is None:
                continue
            if event["kind"] == "closed":
                raise BrainError("Codex stopped")
            if event["kind"] == "request":
                self._client.respond_error(event["id"], -32000, "not available")
                continue
            params = event.get("params") or {}
            about = params.get("turnId") or (params.get("turn") or {}).get("id")
            if params.get("threadId") != self._thread or (turn and about and about != turn):
                continue  # the rest of a turn whose answer was already taken
            if event.get("method") == "item/agentMessage/delta" and isinstance(params.get("delta"), str):
                answer += params["delta"]
                if "}" in params["delta"] and first_object(answer) is not None:
                    return answer
            item = params.get("item") or {}
            if event.get("method") == "item/completed" and item.get("type") == "agentMessage":
                answer = item.get("text") or answer
                if first_object(answer) is not None:
                    return answer
            if event.get("method") == "turn/completed":
                self._active = None
                turn_ = params.get("turn") or {}
                if turn_.get("status") != "completed":
                    from ..codex_bridge.service import _turn_failure
                    raise BrainError(_codex_failure(_turn_failure(turn_.get("error"))))
                return answer
        self._interrupt(turn)
        raise BrainError("Codex took too long to answer")

    def _interrupt(self, turn: Any) -> None:
        from ..codex_bridge.app_server import AppServerError
        self._failed = True  # a new thread is quicker than waiting for this one to settle
        try:
            self._client.request("turn/interrupt", {"threadId": self._thread, "turnId": turn}, _INTERRUPTED_SEC)
        except AppServerError as exc:
            debug_log(f"Codex turn not interrupted ({exc.reason})", "autopilot")

    def close(self) -> None:
        from ..codex_bridge.app_server import AppServerError
        if self._client.alive and self._client.generation == self._generation:
            try:
                self._client.request("thread/unsubscribe", {"threadId": self._thread}, _INTERRUPTED_SEC)
            except AppServerError:
                pass


def _codex_failure(reason: str) -> str:
    """What the Codex reply mode says about ``reason``, without its advice to switch the reply mode."""
    from ..codex_bridge.service import FAILURE_MESSAGES
    return FAILURE_MESSAGES.get(reason, FAILURE_MESSAGES["turn_failed"])


class CodexBrain(SessionBrain):
    name = NAMES[CODEX]

    def __init__(self, cfg: Any, client_factory: Optional[Callable[[Any, Path], Any]] = None):
        super().__init__()
        self._cfg = cfg
        self._factory = client_factory
        self._client: Any = None
        self._starting = threading.Lock()
        self._isolation: dict = {}

    def turn_options(self) -> dict:
        options: dict = {}
        if self._cfg.autopilot_codex_effort:
            options["effort"] = self._cfg.autopilot_codex_effort
        if self._cfg.autopilot_codex_fast:
            options["serviceTier"] = "priority"
        else:
            options["serviceTierForTurn"] = "default"
        return options

    def _started(self) -> Any:
        """The app-server child of this brain, started and signed in."""
        from ..codex_bridge.app_server import AppServerError, account_failure, thread_isolation_config
        from ..codex_bridge.lifecycle import build_client
        with self._starting:
            if self._closed:
                raise RequestCancelled()
            if self._client is not None and self._client.alive:
                return self._client
            directory = _runtime_dir()
            client = self._client or (self._factory or build_client)(self._cfg, directory)
            # Construction and startup can block. Publish under the same lock as close,
            # without making Stop wait on either operation.
            with self._lock:
                closed = self._closed
                if not closed:
                    self._client = client
            if closed:
                client.close()
                raise RequestCancelled()
            try:
                client.start()
                if self._closed:
                    raise RequestCancelled()
                failure = account_failure(client.request("account/read", {}, START_TIMEOUT_SEC))
                if not failure:
                    settings = client.request("config/read", {"cwd": str(directory)}, START_TIMEOUT_SEC)
                    self._isolation = thread_isolation_config(settings.get("config") or {})
            except AppServerError as exc:
                failure = "not_found" if exc.reason == "not_found" else "start_failed"
            finally:
                # Close may have reached the client before start created its child.
                if self._closed:
                    client.close()
            if self._closed:
                raise RequestCancelled()
            if failure:
                client.close()
                raise BrainError(_codex_failure(failure))
            return client

    def check(self) -> None:
        self._started()

    def _open(self, system: str) -> Any:
        from ..codex_bridge.app_server import AppServerError
        client = self._started()
        generation = client.generation
        try:
            thread = client.request("thread/start", {
                "ephemeral": True, "cwd": str(_runtime_dir()), "model": self._cfg.autopilot_codex_model,
                "serviceTier": "priority" if self._cfg.autopilot_codex_fast else "default",
                "allowProviderModelFallback": False, "sandbox": "read-only", "approvalPolicy": "never",
                "environments": [], "config": self._isolation, "baseInstructions": system,
            }, START_TIMEOUT_SEC)
        except AppServerError as exc:
            detail = "the chosen model may not be available" if exc.reason == "rpc_error" else exc.reason
            raise BrainError(f"Codex could not start a session ({detail})") from None
        debug_log("Codex session ready", "autopilot")
        return _CodexTalk(self, client, (thread.get("thread") or {}).get("id"), generation)

    def close(self) -> None:
        super().close()
        with self._lock:
            client, self._client = self._client, None
        if client is not None:
            threading.Thread(target=client.close, daemon=True, name="autopilot-brain-close").start()


# -- choosing -----------------------------------------------------------------------------------------------------

def _on_this_pc(backend: Any, model: str) -> bool:
    """Whether ``model`` is served from this PC: a loopback address, and not one Ollama passes on to its own cloud."""
    from urllib.parse import urlsplit
    from ..utils.local_guard import is_loopback_host
    try:
        host = (urlsplit(backend.base_url).hostname or "").lower()
    except ValueError:
        return False
    return is_loopback_host(host) and not model.lower().endswith(("-cloud", ":cloud"))


def chosen(cfg: Any, reply_mode: str) -> str:
    """Which brain the settings ask for while ``reply_mode`` is active."""
    choice = getattr(cfg, "autopilot_brain", FOLLOW)
    return reply_mode if choice not in CHOICES or choice == FOLLOW else choice


def create(cfg: Any, which: str) -> Any:
    """The brain for ``which``. Starts nothing. Raises ``BrainError`` when settings do not allow it; its ``name`` is
    empty only when the screen stays on this PC."""
    from ..llm import Tier, get_llm_backend, resolve_model
    if which == LOCAL:
        backend = get_llm_backend(cfg)
        model = getattr(cfg, "autopilot_local_model", "") or resolve_model(cfg, Tier.CHAT)
        name = "" if _on_this_pc(backend, model) else "your model server"
        brain: Any = ChatBrain(backend, model, name=name,
                               structured=getattr(cfg, "llm_provider", "ollama") == "ollama")
    elif which in (CODEX, CLAUDE):
        if getattr(cfg, f"{which}_enabled", False) is not True:
            raise BrainError(f"{NAMES[which]} is not allowed in Settings")
        brain = CodexBrain(cfg) if which == CODEX else ClaudeBrain(cfg)
    elif which == API:
        from ..api_connection import base_address, read_key
        from ..llm.openai_compatible import OpenAICompatibleBackend
        address, model = base_address(getattr(cfg, "api_base_url", "")), getattr(cfg, "api_model", "")
        if getattr(cfg, "api_enabled", False) is not True or not address or not model:
            raise BrainError("the API connection is not set up in Settings")
        key = read_key(address)
        if not key:
            raise BrainError("save a key for this address in Settings under Assistant, Custom API")
        brain = ChatBrain(OpenAICompatibleBackend(address, key), model,
                          name=getattr(cfg, "api_display_name", "") or "API", sees_images=True,
                          effort=getattr(cfg, "api_reasoning_effort", ""))
    else:
        raise BrainError("no model is chosen for it in Settings")
    if brain.name and getattr(cfg, "autopilot_share_with_cloud", False) is not True:
        raise BrainError(f"it would send what is on your screen to {brain.name}. Allow that in Settings, under "
                         "Autopilot, or choose the local model there")
    return brain
