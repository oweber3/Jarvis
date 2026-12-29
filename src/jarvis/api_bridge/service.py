"""Chat Completions turns on the shared bridge broker. Only the query thread can execute tools."""
from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field

from ..api_connection import base_address, read_key, valid_key
from ..bridge.broker import State
from ..bridge.service_base import BridgeServiceBase, Completion, Execute, Session, SessionFailure, Tools, tool_snapshot
from ..bridge.settings import bridge_settings
from ..bridge.tools import EXECUTE_TOOL, execute_catalogue_description, execute_input_schema
from ..debug import debug_log
from .prompts import session_instructions
from .transport import Response, Transport


_FAILURES = {
    "configuration": "Set a valid API base address and model in Settings, API Replies.",
    "missing_key": "Enter an API key for this address in Settings, API Replies.",
    "bad_key": "The API provider refused the key. Check the key and access to this model.",
    "no_credit": "The API provider reports that payment or credit is required.",
    "rate_limit": "The API provider's rate limit or credit allowance has been reached.",
    "model_unavailable": "The API provider could not find the model or endpoint. Check the model and base address.",
    "tools_unsupported": "The API provider rejected the request. Check the model, streaming and tool support, "
                         "and the reasoning effort setting.",
    "redirect": "The API address redirected the request. Check the base address.",
    "service_unavailable": "The API service is unavailable.",
    "unreachable": "I could not reach the API provider or the connection was lost.",
    "disconnected": "The API connection ended before the reply was complete.",
    "timeout": "The API provider did not answer in time.",
    "too_large": "The API response exceeded the size limit.",
    "invalid_response": "The API provider returned an invalid reply or tool call.",
    "no_answer": "The API model finished without a valid answer.",
    "too_many_calls": "The API model reached its tool limit.",
    "payload_too_large": "That request is too long to send to the API provider.",
    "bridge_busy": "I am still working on your previous request.",
}


def failure_text(reason: str) -> str:
    message = _FAILURES.get(reason, "The API provider could not finish that request.")
    return message if reason == "bridge_busy" else message + ' Say "go local" or choose Local in the tray.'


@dataclass
class _Turn(Session):
    payload: dict = field(default_factory=dict, repr=False)
    pending: queue.Queue[Response] | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    usage: dict[str, int] = field(default_factory=dict)
    batches: int = 0


def _user(text, images):
    if not images:
        return {"role": "user", "content": text}
    parts = [{"type": "text", "text": text}]
    for image in images:
        parts.append({"type": "image_url", "image_url": {"url": f"data:{image.mime_type};base64,{image.data}"}})
    return {"role": "user", "content": parts}


class ApiBridgeService(BridgeServiceBase[_Turn, tuple]):
    mode = "api"
    accepts_images = True
    failure_text = staticmethod(failure_text)

    def __init__(self, cfg, executor=None, confirmation_store=None, tools_provider=None,
                 clock=time.monotonic, key_reader=read_key, usage_sink=None):
        super().__init__(cfg, executor, confirmation_store, tools_provider or (lambda c: tool_snapshot(c, "api")),
                         clock, spare_wait_sec=0.05)
        self._key_reader = key_reader
        self._usage_sink = usage_sink
        self._transport = Transport(key_reader)

    def _ensure_ready(self):
        self._address = base_address(getattr(self._cfg, "api_base_url", ""))
        if not self._address or not getattr(self._cfg, "api_model", ""):
            return "configuration"
        try:
            if not valid_key(self._key_reader(self._address)):
                return "missing_key"
        except Exception:
            return "missing_key"
        return None

    def _reset_ready(self):
        self._transport.close()
        self._transport = Transport(self._key_reader)

    def _ready_for_spare(self):
        # Preparing a spare builds only the stable catalogue, with no network traffic.
        return bool(getattr(self, "_address", ""))

    def _session_key(self, tools: Tools):
        return self._cfg.api_model, getattr(self._cfg, "api_reasoning_effort", ""), tools

    def _open_session(self, key, *, spare):
        model, effort, tools = key
        function = {"name": EXECUTE_TOOL, "description": execute_catalogue_description(),
                    "parameters": execute_input_schema(dict(sorted(tools.items())), catalogue=True)}
        return _Turn(uuid.uuid4().hex, payload={
            "model": model, "messages": [],
            **({"reasoning_effort": effort} if effort else {}),
            "tools": [{"type": "function", "function": function}],
            "stream": True, "stream_options": {"include_usage": True},
        })

    def _start_turn(self, session, text, images):
        session.payload["messages"].append(_user(text, images))
        # The host issues the request ID. Network work starts only after the broker accepts the turn.
        return json.loads(text.removeprefix("Jarvis request "))["request_id"]

    def _poll(self, session: _Turn, execute: Execute):
        if session.pending is None:
            if not session.batches:
                # The query thread owns the speaker policy, including the private personality fence.
                session.payload["messages"].insert(0, {"role": "system", "content": session_instructions(self._cfg)})
            pending = session.pending = queue.Queue(maxsize=1)
            transport, address = self._transport, self._address
            deadline = time.monotonic() + self.broker.remaining_sec(session.turn_id)

            def send():
                if self.broker.state_of(session.turn_id) == State.ACTIVE:
                    pending.put(transport.post(address, session.payload, session.cancelled, deadline))

            threading.Thread(target=send, name="api-stream", daemon=True).start()
        try:
            response = session.pending.get(timeout=0.05)
        except queue.Empty:
            return None
        session.pending = None
        for field_name, count in response.usage.items():
            session.usage[field_name] = session.usage.get(field_name, 0) + count
        if response.error:
            raise SessionFailure(response.error)
        message = response.message
        calls = message.get("tool_calls")
        if not calls:
            return Completion("completed", None, message["content"])
        session.batches += 1
        if session.batches > bridge_settings(self._cfg, self.mode).max_tool_calls:
            raise SessionFailure("too_many_calls")
        messages = session.payload["messages"]
        messages.append(message)
        pictures = []
        for call in calls:
            if self.broker.state_of(session.turn_id) != State.ACTIVE:
                return None
            function = call["function"]
            envelope = function["arguments"]
            function["arguments"] = json.dumps(envelope, separators=(",", ":"))
            if function["name"] == EXECUTE_TOOL:
                result, images = execute(call["id"], envelope, session.thread_id, session.turn_id)
                pictures.extend(images)
            else:
                result = {"status": "refused", "reason": "unknown_tool"}
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)})
            if result["status"] == "awaiting_confirmation":
                return None
        if pictures:
            messages.append(_user("Screen captures from the tool results, for reference only.", pictures))
        return None

    def _collect_usage(self, session):
        if session.usage:
            if self._usage_sink:
                self._usage_sink(dict(session.usage))
            counts = ", ".join(f"{name}={count}" for name, count in session.usage.items())
            print(f"  🧮 API tokens: {counts}", flush=True)
            debug_log(f"tokens {counts}", self.mode)

    def _interrupt(self, session):
        session.cancelled.set()
        debug_log("stream interrupted", self.mode)

    def _dispose(self, session):
        session.cancelled.set()

    def _shutdown(self):
        self._transport.close()
