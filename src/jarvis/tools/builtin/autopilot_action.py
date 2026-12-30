"""One action of an Autopilot Control session on its way through central safety.

Internal: it is never offered to a model, a routine or a cloud bridge, and does nothing without the single-use token of
an action the running session has just decided on. Arguments and logs therefore hold no names, text or coordinates. See
``autopilot/autopilot.spec.md``, Safety.
"""
from typing import Any, Dict, Optional

from ..base import Tool, ToolContext
from ..types import ToolExecutionResult


def _loop() -> Any:
    from ...autopilot import session
    service = session.get_service()
    return service.loop if service is not None else None


class AutopilotActionTool(Tool):
    @property
    def name(self) -> str:
        return "autopilotAction"

    @property
    def description(self) -> str:
        return "Internal: one action of a running Autopilot session."

    @property
    def inputSchema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {"token": {"type": "string"}}, "required": ["token"]}

    def classify_safety(self, args: Optional[Dict[str, Any]], cfg: Any) -> Any:
        from ..confirmation import ConfirmationRequest, SafetyTier
        loop, token = _loop(), str((args or {}).get("token") or "")
        if loop is None:
            tier, action, reason = SafetyTier.DENY, self.name, "Autopilot is not controlling anything."
        else:
            judged = loop.judge(token)
            tier, action, reason = SafetyTier(judged.tier), judged.action or self.name, judged.reason
        return ConfirmationRequest(read_back=(loop.question(token) if loop else "") or None, tool_name=self.name, tier=tier, action=action, target="",
                                   parameters={"token": token}, reason=reason or None,
                                   consequence="Autopilot will do this once, then look at the screen again.")

    def run(self, args: Optional[Dict[str, Any]], context: ToolContext) -> ToolExecutionResult:
        from .windows._common import ActionOutcomeUnknown, unknown_outcome
        loop = _loop()
        if loop is None:
            return ToolExecutionResult(False, None, "Autopilot is not controlling anything.")
        try:
            done, words = loop.perform(str((args or {}).get("token") or ""))
        except ActionOutcomeUnknown:
            return unknown_outcome()
        return ToolExecutionResult(done, words, None if done else words)
