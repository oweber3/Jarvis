"""Common types and result classes for tools."""

from dataclasses import dataclass
from typing import Optional, Tuple


OUTCOME_UNKNOWN_REPLY = "The action may still complete, but its outcome is unknown."
OUTCOME_UNKNOWN_MODEL_NOTE = (
    "Do not repeat the action or make any more tool calls in this request. Report the uncertainty."
)


@dataclass(frozen=True)
class ToolImage:
    """An image a tool hands the model beside its text: MIME type and base64 data. Never stored."""
    mime_type: str
    data: str


@dataclass
class ToolExecutionResult:
    """Result object for tool execution."""
    success: bool
    reply_text: Optional[str]
    error_message: Optional[str] = None
    # Delivered with this result only, to models that can see (screenshot.spec.md, Delivery to the model).
    images: Tuple[ToolImage, ...] = ()
    outcome_unknown: bool = False

    @property
    def model_text(self) -> str:
        """The report for a model, including guidance that is never read back as part of the result."""
        if self.outcome_unknown:
            text = f"{OUTCOME_UNKNOWN_REPLY} {OUTCOME_UNKNOWN_MODEL_NOTE}"
            if self.reply_text and self.reply_text != OUTCOME_UNKNOWN_REPLY:
                text += f"\n\n{self.reply_text}"
            return text
        return self.reply_text or self.error_message or ""


@dataclass(frozen=True)
class StepNote:
    """How a tool words one finished call in the web chat's tool steps (``Tool.step_note``).

    ``label`` is a short action phrase and ``summary`` an optional short outcome. Both are shown to the
    owner, so they hold nothing the tool's spec keeps out of results: no paths, addresses, window titles
    or content."""
    label: str
    summary: Optional[str] = None
