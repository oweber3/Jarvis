"""Offer a preview. The tool has no operation or argument that can accept an edit."""
from __future__ import annotations

from ...base import Tool
from ...request_scope import current_call, request_origin, selection_target
from ._common import disabled_result, failure


def voice_edit_hint(selected: bool) -> str:
    status = ("The user has already highlighted a passage in the active editor."
              if selected else "The editSelection tool checks for highlighted text in the active editor.")
    return (f"PC voice input. {status} An editing request without a quoted passage refers to that selection. "
            "To shorten, fix grammar, change tone or translate it, call editSelection with {} immediately. "
            "The tool reads the text and previews the change privately. Ignore the selection for other "
            "tasks such as launching an application (appControl).")


class EditSelectionTool(Tool):
    name = "editSelection"
    log_arguments = False
    description = (
        "Edit selected text: make this shorter, fix the grammar, make it more formal, translate this to Spanish "
        "or any language. The tool can see the highlighted text privately. Call directly with no "
        "arguments. Never copy, type, paste or read the selection yourself. Only for voice requests "
        "about highlighted text on this PC, not text supplied in chat."
    )
    inputSchema = {"type": "object", "properties": {}, "additionalProperties": False}

    def run(self, args, context):
        from ....selection_edit.service import begin
        if blocked := disabled_result(context):
            return blocked
        if args or request_origin() != "voice":
            return failure("Ask by voice at the PC to edit selected text.")
        call = current_call()
        if call.allowed_tools is not None and self.name not in call.allowed_tools:
            return failure("Editing selected text is disabled for this mode.")
        from contextlib import nullcontext
        from ....reply.cancellation import cancel_scope
        target = selection_target()
        with cancel_scope(target.stop) if target and target.stop else nullcontext():
            return begin(context.cfg, context.redacted_text, target, call.request_ref, context.language)
