"""Runs one ``jarvis_execute`` call through the central tool path on the request's query thread.

Shared by every bridge so validation, dedupe, confirmation, redaction and bounds behave the same
whichever model asked. See ``bridge.spec.md``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from ..debug import debug_log
from ..tools.schema_validation import validate_arguments
from ..tools.types import OUTCOME_UNKNOWN_REPLY, ToolImage
from ..utils.redact import redact
from .broker import Broker
from .settings import bridge_settings
from .tools import CLOUD_GATED_TOOLS

AWAITING_TEXT = "Jarvis is asking the user to confirm. Make no more calls and end this turn."


@dataclass
class ToolCallRunner:
    broker: Broker
    store: Any
    executor: Callable[..., Any]
    cfg: Any
    mode: str = "bridge"

    def execute(self, rid: str, call_id: str, envelope: Any, thread_id: Any, turn_id: Any, db: Any,
                language: Optional[str], quiet: bool, redacted: str
                ) -> Tuple[Dict[str, Any], Optional[str], Tuple[ToolImage, ...]]:
        """Run the call ``envelope`` (``request_id``, ``tool_name``, ``arguments``).

        Returns the result data for the model, the question Jarvis asks when the call now waits for the
        user's confirmation, and the images a successful, freshly run tool hands the model.
        """
        if not isinstance(envelope, dict):
            return {"status": "refused", "reason": "invalid_arguments",
                    "error": validate_arguments(None, envelope) or "the call is not an object"}, None, ()
        if envelope.get("request_id") != rid:
            return {"status": "refused", "reason": "wrong_request"}, None, ()
        tool, arguments = envelope.get("tool_name"), envelope.get("arguments", {})
        if not isinstance(tool, str) or not call_id:
            problem = "tool_name is not a string" if not isinstance(tool, str) else "the call has no ID"
            return {"status": "refused", "reason": "invalid_arguments", "error": problem}, None, ()
        if tool in CLOUD_GATED_TOOLS and tool not in bridge_settings(self.cfg, self.mode).shared_private_sources:
            return {"status": "refused", "reason": "not_allowed"}, None, ()
        if tool == "editSelection" and not bridge_settings(self.cfg, self.mode).share_selected_text:
            return {"status": "refused", "reason": "not_allowed"}, None, ()
        decision = self.broker.begin_execute(rid, call_id, tool, arguments, thread_id, turn_id)
        if decision.kind == "refused":
            refused = {"status": "refused", "reason": decision.reason}
            if decision.text:
                refused["error"] = decision.text
            return refused, None, ()
        if decision.kind == "uncertain":
            return {"status": "uncertain", "text": decision.text}, None, ()
        if decision.kind == "stored":
            return {"status": decision.status, "text": decision.text, "repeated": True}, None, ()
        try:
            # The request's snapshot goes with the call, so a routine run by it can use only those tools.
            # Only a direct bridge call carries its recipient. Routine steps and approvals cannot
            # acquire this authority by retaining a snapshot.
            recipient = {"bridge_mode": self.mode} if tool == "memorySearch" else {}
            result = self.executor(db, self.cfg, tool, arguments, "", redacted, redacted,
                                   language=language, quiet=quiet, request_ref=rid,
                                   allowed_tools=self.broker.allowed_tool_names(rid), **recipient)
        except Exception as exc:
            debug_log(f"tool {tool} raised {type(exc).__name__}", self.mode)
            self.broker.record_uncertain(rid, call_id)
            return ({"status": "uncertain", "text": "The action failed part way; its outcome is uncertain."},
                    None, ())
        # A permission can be withdrawn while a slow source is producing its answer.
        if tool in CLOUD_GATED_TOOLS and tool not in bridge_settings(self.cfg, self.mode).shared_private_sources:
            self.broker.record_result(rid, call_id, "refused", "")
            return {"status": "refused", "reason": "not_allowed"}, None, ()
        text = redact(result.model_text)
        pending = None if result.success else self.store.pending_for_ref(rid)
        if pending is not None:
            if self.broker.mark_awaiting_confirmation(rid, call_id, pending.request.id):
                return {"status": "awaiting_confirmation", "text": AWAITING_TEXT}, text, ()
            # The request ended while the tool ran, so nobody will hear the question: drop it, or a
            # later "yes" could approve an action the user was never asked about.
            self.store.discard_pending(pending.request.id, "cancelled")
            debug_log("confirmation for an ended request discarded", self.mode)
            return {"status": "refused", "reason": "not_active"}, None, ()
        status = "uncertain" if result.outcome_unknown else ("ok" if result.success else "error")
        unknown_reply = redact(result.reply_text or OUTCOME_UNKNOWN_REPLY) if result.outcome_unknown else None
        if self.broker.record_result(rid, call_id, status, text, unknown_reply=unknown_reply):
            images = tuple(result.images or ()) if status == "ok" else ()
            return {"status": status, "text": self.broker.result_text(rid, call_id)}, None, images
        return {"status": "uncertain", "text": "The request ended before the action reported."}, None, ()
