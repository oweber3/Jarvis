"""Turn Autopilot on and off, or say whether it is on.

Registered only on Windows when ``autopilot_enabled`` is on (``registry.configure_autopilot_tool``) and never offered to
a cloud model. ``start`` works only for the user's own spoken or typed command (the fast path), at the PC: a model, a
routine, a schedule or a phone is refused. The session lives in ``jarvis.autopilot.session``. See
``autopilot/autopilot.spec.md``.
"""
from typing import Any, Dict, Optional

from ...debug import debug_log
from ..base import Tool, ToolContext
from ..types import ToolExecutionResult

_ACTIONS = ["start", "stop", "status"]
_LEVELS = ["guide", "control"]
_HAND_BACK = "hand_back"  # from the user's own phrases, not offered to a model


def _fail(message: str) -> ToolExecutionResult:
    return ToolExecutionResult(success=False, reply_text=message, error_message=message)


class AutopilotControlTool(Tool):
    @property
    def name(self) -> str:
        return "autopilotControl"

    @property
    def description(self) -> str:
        # The router reads only the first 120 characters.
        return ("Autopilot (on-screen guide mode): stop it, or check whether it is on. Only the user can start it, by "
                "saying \"start autopilot\" to be shown things or \"take control\" to have them done. NOT for clicking a control (uiControl) or for looking at the screen "
                "once (screenshot).")

    @property
    def inputSchema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": _ACTIONS,
                           "description": "stop ends Autopilot; status says whether it is on; start works only when "
                                          "the user says the start phrase themselves."},
                "level": {"type": "string", "enum": _LEVELS, "description": "For start: guide shows, control acts."},
            },
            "required": ["action"],
        }

    def run(self, args: Optional[Dict[str, Any]], context: ToolContext) -> ToolExecutionResult:
        from ...autopilot import session
        from ..request_scope import from_phone, user_command
        action = str((args or {}).get("action") or "").strip().lower()
        if action not in (*_ACTIONS, _HAND_BACK):
            return _fail(f"Unknown action '{action}'. Use one of: {', '.join(_ACTIONS)}.")
        level = str((args or {}).get("level") or _LEVELS[0]).strip().lower()
        if level not in _LEVELS:
            return _fail(f"Unknown level '{level}'. Use one of: {', '.join(_LEVELS)}.")
        service = session.get_service()
        if service is None:
            return _fail("Autopilot is turned off in Settings (Computer control, Autopilot).")
        debug_log(f"autopilotControl action={action}", "autopilot")
        if action == "status":
            on = service.level
            return ToolExecutionResult(True, f"Autopilot is on, in {on.capitalize()}." if on else "Autopilot is off.")
        if action == "stop":
            return ToolExecutionResult(True, "Autopilot is off." if service.stop("asked")
                                       else "Autopilot was not on.")
        if action == _HAND_BACK:
            if service.level != "control":
                return ToolExecutionResult(True, "I am not in control.")
            return ToolExecutionResult(True, service.hand_back())
        if from_phone():
            debug_log("autopilotControl start refused: the request came from a phone", "autopilot")
            return _fail("Autopilot shows things on the PC screen, so it can only be started at the PC.")
        if user_command() != self.name:
            debug_log("autopilotControl start refused: not the user's own command", "autopilot")
            return _fail("Only the user can start Autopilot. Tell them to say \"start autopilot\".")
        try:
            outcome = service.start(level)
        except session.AutopilotUnavailable as exc:
            service.report_refusal(str(exc))
            return _fail(f"Autopilot did not start: {exc}")
        if outcome == "already":
            return ToolExecutionResult(True, "Autopilot is already on.")
        name = service.brain_name
        shared = f" {name[0].upper() + name[1:]} sees your screen while it is on." if name else ""
        if level == "control":
            return ToolExecutionResult(True, f"I have control. Tell me what to do, and say stop to end it.{shared}")
        return ToolExecutionResult(True, "Autopilot is on. Ask me where something is or how to do something, and I "
                                         f"will show you. Say stop when you are done.{shared}")
