"""Claude Code stream-json transport for the shared bridge service. See claude_bridge.spec.md."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..bridge.model_catalog import claude_models, save_reported_models
from ..bridge.service_base import (
    BridgeServiceBase, Completion, Execute, Session, SessionFailure, Tools, tool_snapshot,
)
from ..bridge.settings import bridge_settings
from ..bridge.tools import ANSWER_SCHEMA, EXECUTE_TOOL, execute_catalogue_description, execute_input_schema
from ..debug import debug_log
from ..tools.types import ToolImage
from .cli import ClaudeCliError, session_args, sign_in_failure
from .prompts import INSTRUCTIONS_VERSION, session_instructions

_POLL_SEC = 0.2
_START_TIMEOUT_SEC = 20.0
_CLOSE_TIMEOUT_SEC = 2.0
# Tool rounds plus the turns that produce the structured answer.
_EXTRA_TURNS = 3
_INTERRUPTED = frozenset({"cancelled", "aborted_streaming", "aborted_tools"})
_SWITCH_HINT = " Say \"go local\" or choose Local in the tray to switch Jarvis to local mode."

FAILURE_MESSAGES = {
    "not_found": "I could not find Claude Code. Install it, or set its Program path in Settings, Cloud Modes (an advanced setting).",
    "start_failed": "Claude Code could not be started in the background.",
    "signed_out": "Claude Code is not signed in. Run claude auth login with your Claude subscription, "
                  "then try again.",
    "api_key_auth": "Claude Code is not signed in with a Claude subscription. Claude mode only uses that "
                    "sign-in, so nothing was sent.",
    "model_unavailable": "The Claude model in settings is not one Claude Code offers to this account.",
    "effort_unsupported": "The effort level in settings is not supported by the Claude model.",
    "session_failed": "Claude could not start working on that request.",
    "process_exited": "Claude Code stopped unexpectedly. Anything it had already done was not repeated.",
    "usage_limit": "Your Claude usage limit has been reached.",
    "service_unavailable": "The Claude service is not available at the moment.",
    "max_turns": "Claude took too many steps on that request and stopped.",
    "turn_failed": "Claude could not finish that request.",
    "interrupted": "Claude stopped before finishing that request.",
    "no_answer": "Claude finished without giving an answer.",
    "bridge_busy": "I am still working on your previous request.",
    "payload_too_large": "That request is too long to send to Claude.",
    "timeout": "Claude did not answer in time.",
}


def failure_text(reason: str) -> str:
    base = FAILURE_MESSAGES.get(reason, f"Claude could not take that request ({reason}).")
    if reason == "bridge_busy":
        return base
    return base + _SWITCH_HINT


def claude_tool_snapshot(cfg: Any) -> Tools:
    return tool_snapshot(cfg, "claude")


def execute_mcp_tool(tools: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """``jarvis_execute`` as the in-process MCP server lists it. Claude Code cuts a tool description
    after 2048 characters but passes the input schema whole, so the catalogue travels in the schema."""
    return {"name": EXECUTE_TOOL, "description": execute_catalogue_description(),
            "inputSchema": execute_input_schema(tools, catalogue=True)}


def _result_status(frame: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """The turn status and failure reason of a ``result`` frame."""
    if frame.get("subtype") == "success" and not frame.get("is_error"):
        return "completed", None
    terminal = frame.get("terminal_reason")
    if terminal in _INTERRUPTED:
        return "interrupted", "interrupted"
    status = frame.get("api_error_status")
    if status in (401, 403):
        return "failed", "signed_out"
    if status == 429:
        return "failed", "usage_limit"
    if isinstance(status, int) and status >= 500:
        return "failed", "service_unavailable"
    if frame.get("subtype") == "error_max_turns" or terminal == "max_turns":
        return "failed", "max_turns"
    return "failed", "turn_failed"


@dataclass(frozen=True)
class _SessionKey:
    model: str
    effort: Optional[str]
    instructions: str
    tools: Tools


@dataclass(kw_only=True)
class _Live(Session):
    session: Any
    tools: Tools
    output_id: str | None = None


class ClaudeBridgeService(BridgeServiceBase[_Live, _SessionKey]):
    mode = "claude"
    accepts_images = True
    failure_text = staticmethod(failure_text)

    def __init__(
        self,
        cfg: Any,
        session_factory: Callable[[str, List[str]], Any],
        executor: Optional[Callable[..., Any]] = None,
        confirmation_store: Any = None,
        tools_provider: Optional[Callable[[Any], Dict[str, Dict[str, Any]]]] = None,
        clock: Callable[[], float] = time.monotonic,
        instructions_provider: Optional[Callable[[], str]] = None,
        auth_reader: Optional[Callable[[], Dict[str, Any]]] = None,
        start_timeout_sec: float = _START_TIMEOUT_SEC,
    ):
        super().__init__(cfg, executor, confirmation_store, tools_provider or claude_tool_snapshot, clock,
                         spare_wait_sec=_CLOSE_TIMEOUT_SEC)
        self._factory = session_factory
        self._instructions = instructions_provider or (lambda: session_instructions(self._cfg))
        self._auth_reader = auth_reader or (lambda: {})
        self._start_timeout = start_timeout_sec
        self._max_turns = bridge_settings(cfg, self.mode).max_tool_calls + _EXTRA_TURNS
        self._reset_ready()

    def _reset_ready(self) -> None:
        self._effort: Optional[str] = None
        self._ready = False

    def _ready_for_spare(self) -> bool:
        return self._ready

    def _ensure_ready(self) -> Optional[str]:
        """Check sign-in, then the model and effort the CLI offers. Returns a failure reason or None."""
        if self._closed or self._ready:
            return None
        try:
            auth = self._auth_reader()
        except ClaudeCliError as exc:
            debug_log(f"claude auth status failed ({exc.reason})", "claude")
            return "not_found" if exc.reason == "not_found" else "start_failed"
        failure = sign_in_failure(auth)
        if self._closed:
            return None
        if failure is not None:
            debug_log(f"claude sign-in refused ({failure})", "claude")
            return failure
        try:
            probe, init = self._start_session(self._session_key({}))
        except ClaudeCliError as exc:
            return self._start_failure(exc)
        self._close_session(probe)
        self._models = claude_models(init.get("models") or [])
        save_reported_models("claude", self._models)
        failure, effort = self._check_model(init.get("models") or [])
        if failure is not None:
            debug_log(f"claude preflight refused ({failure})", "claude")
            return failure
        self._effort, self._ready = effort, True
        debug_log(f"claude ready (instructions v{INSTRUCTIONS_VERSION})", "claude")
        return None

    def _check_model(self, models: List[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
        wanted = str(getattr(self._cfg, "claude_model", "") or "")
        effort = str(getattr(self._cfg, "claude_effort", "") or "")
        entry = next((m for m in models if isinstance(m, dict) and wanted and m.get("value") == wanted), None)
        if entry is None:
            return "model_unavailable", None
        levels = entry.get("supportedEffortLevels") or []
        if not levels:
            return None, None
        if effort and effort not in levels:
            return "effort_unsupported", None
        return None, effort or None

    @staticmethod
    def _start_failure(exc: ClaudeCliError) -> str:
        debug_log(f"claude session start failed ({exc.reason})", "claude")
        return "not_found" if exc.reason == "not_found" else "start_failed"

    def _session_key(self, tools: Tools) -> _SessionKey:
        return _SessionKey(self._cfg.claude_model, self._effort, self._instructions(), tools)

    def _open_session(self, key: _SessionKey, *, spare: bool) -> _Live:
        try:
            return self._start_session(key)[0]
        except ClaudeCliError as exc:
            if not spare:
                self._reset_ready()
            raise SessionFailure(self._start_failure(exc)) from None

    def _start_session(self, key: _SessionKey) -> Tuple[_Live, Dict[str, Any]]:
        """Start a session and complete its handshake, including the MCP tool listing."""
        session_id = str(uuid.uuid4())
        args = session_args(model=key.model, effort=key.effort, max_turns=self._max_turns,
                            system_prompt=key.instructions, answer_schema=ANSWER_SCHEMA, session_id=session_id)
        session = self._factory(session_id, args)
        live = _Live(session_id, session=session, tools=key.tools)
        session.start()
        try:
            init_id = session.send_control("initialize")
            deadline = time.monotonic() + self._start_timeout
            init: Optional[Dict[str, Any]] = None
            listed = False
            while (init is None or not listed) and not self._closed and time.monotonic() < deadline:
                event = session.poll_event(_POLL_SEC)
                if event is None:
                    continue
                if event.get("kind") == "closed":
                    raise ClaudeCliError("closed", str(event.get("reason")))
                if event.get("kind") == "control_response" and event.get("request_id") == init_id:
                    response = event.get("response") or {}
                    if response.get("subtype") != "success":
                        raise ClaudeCliError("start_failed", "initialize refused")
                    init = response.get("response") or {}
                elif event.get("kind") == "control_request":
                    marker = self._handle_control(live, event, None)
                    if marker == "call":
                        raise ClaudeCliError("start_failed", "tool call before any request")
                    listed = listed or marker == "tools_listed"
                elif event.get("kind") == "message":
                    # A session that is already doing something before Jarvis sent a request is not used.
                    raise ClaudeCliError("start_failed", "activity before any request")
            if init is None or not listed:
                raise ClaudeCliError("timeout", "initialize")
            return live, init
        except Exception:
            self._close_session(live)
            raise

    def _start_turn(self, session: _Live, text: str, images: list[ToolImage]) -> str:
        try:
            session.session.send_user_text(text, images)
        except ClaudeCliError:
            raise SessionFailure("process_exited") from None
        return uuid.uuid4().hex

    def _poll(self, session: _Live, execute: Execute) -> Completion | None:
        event = session.session.poll_event(_POLL_SEC)
        if not event:
            return None
        kind = event.get("kind")
        if kind == "stream_gap":
            self._stream_gap(session)
            return None
        if kind == "closed":
            session.turn_done = True
            raise SessionFailure("process_exited")
        if kind == "control_request":
            self._handle_control(session, event, execute)
        elif kind == "message":
            frame = event.get("message") or {}
            if frame.get("session_id", session.thread_id) != session.thread_id or frame.get("parent_tool_use_id"):
                return None
            if event.get("type") != "result":
                if session.stream:
                    self._partial(session, frame)
                return None
            status, failure = _result_status(frame)
            answer = frame.get("structured_output")
            if session.stream and session.stream.voice.begun and not isinstance(answer, dict):
                raise SessionFailure("no_answer")
            return Completion(status, failure, answer if isinstance(answer, dict) else frame.get("result"))
        return None

    @staticmethod
    def _partial(session: _Live, frame: dict) -> None:
        """Only the CLI's StructuredOutput input carries an answer. Ordinary text can be progress."""
        stream = session.stream
        if frame.get("type") == "assistant" and stream.voice.begun:
            # The CLI echoes the completed block before sending the validated result.
            blocks = (frame.get("message") or {}).get("content") or []
            if not any(b.get("type") == "tool_use" and b.get("name") == "StructuredOutput"
                       and b.get("id") == session.output_id for b in blocks):
                stream.replace()
        if frame.get("type") != "stream_event" or frame.get("session_id") != session.thread_id:
            return
        event = frame.get("event") or {}
        kind, index = event.get("type"), event.get("index")
        if kind == "message_start":
            stream.replace()
        elif kind == "content_block_start":
            block = event.get("content_block") or {}
            if (block.get("type") == "tool_use" and block.get("name") == "StructuredOutput"
                    and isinstance(block.get("id"), str) and block["id"] and not block.get("input")
                    and type(index) is int and index >= 0):
                session.output_id = block["id"]
                stream.replace(index)
            else:
                stream.replace()
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            if type(index) is int and delta.get("type") == "input_json_delta":
                stream.feed(index, delta.get("partial_json"))
        elif kind == "message_stop" or (kind == "content_block_stop" and index == stream.key):
            stream.key = None

    def _interrupt(self, session: _Live) -> None:
        session.session.send_control("interrupt")
        debug_log("turn interrupted", "claude")

    def _dispose(self, session: _Live) -> None:
        session.session.close(_CLOSE_TIMEOUT_SEC)

    def _usable(self, session: _Live) -> bool:
        return session.session.alive and not self._spare_tainted(session)

    def _spare_tainted(self, spare: _Live) -> bool:
        """Handle what the spare received while idle. Any turn activity or tool call disqualifies it."""
        tainted = False
        while True:
            event = spare.session.poll_event(0)
            if event is None:
                return tainted
            kind = event.get("kind")
            if kind in ("closed", "message"):
                tainted = True
            elif kind == "control_request" and self._handle_control(spare, event, None) == "call":
                tainted = True

    # -- control requests from the CLI ----------------------------------------------------

    def _handle_control(self, live: _Live, event: Dict[str, Any], execute: Optional[Execute]) -> Optional[str]:
        """Answer one control request. Returns ``tools_listed`` or ``call`` for those MCP methods."""
        request = event.get("request") or {}
        request_id = event.get("request_id")
        subtype = request.get("subtype")
        session = live.session
        try:
            if subtype == "can_use_tool":
                debug_log("declined a permission request", "claude")
                session.respond(request_id, {"behavior": "deny", "message": "Not permitted by Jarvis."})
                return None
            if subtype != "mcp_message":
                debug_log(f"declined control request {subtype}", "claude")
                session.respond_error(request_id, "Not supported by Jarvis.")
                return None
            message = request.get("message") or {}
            method, msg_id = message.get("method"), message.get("id")
            if msg_id is None:
                session.respond(request_id, {"mcp_response": {"jsonrpc": "2.0", "id": 0, "result": {}}})
                return None
            if method == "initialize":
                params = message.get("params") or {}
                result: Dict[str, Any] = {"protocolVersion": params.get("protocolVersion") or "2025-11-25",
                                          "capabilities": {"tools": {}},
                                          "serverInfo": {"name": "jarvis", "version": INSTRUCTIONS_VERSION}}
                self._mcp_result(session, request_id, msg_id, result)
                return None
            if method == "tools/list":
                self._mcp_result(session, request_id, msg_id, {"tools": [execute_mcp_tool(live.tools)]})
                return "tools_listed"
            if method == "ping":
                self._mcp_result(session, request_id, msg_id, {})
                return None
            if method == "tools/call":
                data, images = self._tool_call(live, message, execute)
                content: List[Dict[str, Any]] = [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]
                content.extend({"type": "image", "data": image.data, "mimeType": image.mime_type}
                               for image in images)
                self._mcp_result(session, request_id, msg_id, {"content": content,
                                                               "isError": data.get("status") != "ok"})
                return "call"
            debug_log(f"declined MCP method {method}", "claude")
            session.respond(request_id, {"mcp_response": {"jsonrpc": "2.0", "id": msg_id, "error": {
                "code": -32601, "message": "Not supported by Jarvis."}}})
        except ClaudeCliError:
            pass
        return None

    @staticmethod
    def _mcp_result(session: Any, request_id: Any, msg_id: Any, result: Dict[str, Any]) -> None:
        session.respond(request_id, {"mcp_response": {"jsonrpc": "2.0", "id": msg_id, "result": result}})

    def _tool_call(self, live: _Live, message: Dict[str, Any], execute: Optional[Execute]
                   ) -> Tuple[Dict[str, Any], Tuple[ToolImage, ...]]:
        if execute is None:
            return {"status": "refused", "reason": "no_request"}, ()
        params = message.get("params") or {}
        if params.get("name") != EXECUTE_TOOL:
            return {"status": "refused", "reason": "unknown_tool"}, ()
        return execute(f"mcp-{message.get('id')}", params.get("arguments"), live.thread_id, live.turn_id)
