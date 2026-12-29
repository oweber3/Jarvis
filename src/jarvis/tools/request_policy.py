"""What a request from a shared speaker may do, enforced where tools run.

A voice satellite (an Echo in a room, reached through Home Assistant) hears anyone in the house, so its
requests are not the owner's. ``SATELLITE_POLICY`` is the whole of what they may use: change it here and every
route follows. It is looked up from the request's origin, never passed by a caller, so no caller can forget it.
``run_tool_with_retries`` refuses everything else whichever route asked; the reply engine, the fast path and
the bridge tool snapshot read the same policy only so a model is not offered what would be refused. See
``voice_link/voice_link.spec.md``, What a satellite may do.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Mapping, Optional

from .request_scope import request_origin

SATELLITE_ORIGIN = "satellite"


@dataclass(frozen=True)
class RequestPolicy:
    """The limits of one kind of request. A tool that is not in ``tools`` does not exist for it: built-in,
    MCP or from an extension. Nothing that needs a confirmation ever runs, and no personal memory is read."""
    tools: FrozenSet[str]
    # The kinds of smart home device ``homeControl`` can see. Others are neither changed, listed nor read.
    home_kinds: FrozenSet[str]
    # Said when a deterministic command asks for something else.
    refusal: str
    refusals: Mapping[str, str] = field(default_factory=dict)   # the same, for a particular tool
    # Added to a tool's description in a bridge's snapshot. A bridge treats what comes with a request as
    # reference data, so when to use a tool is said on the tool.
    tool_notes: Mapping[str, str] = field(default_factory=dict)
    # Told to the model, so that it says what it cannot do instead of pretending.
    instructions: str = ""

    def allows(self, tool_name: str) -> bool:
        return tool_name in self.tools

    def visible(self, tools: Mapping[str, Any]) -> Dict[str, Any]:
        """The entries of a tool catalogue this request may use."""
        return {name: tool for name, tool in tools.items() if self.allows(name)}

    def refusal_for(self, tool_name: str) -> str:
        return self.refusals.get(tool_name, self.refusal)


_NO_TIMERS = ("I can't set timers, alarms or reminders from this speaker, because they would only sound at the "
              "computer. Nothing was set.")

SATELLITE_POLICY = RequestPolicy(
    tools=frozenset({"webSearch", "getWeather", "getTime", "calculator", "homeControl"}),
    home_kinds=frozenset({"light"}),
    refusal="I can't do that from this speaker.",
    refusals={"scheduleControl": _NO_TIMERS},
    tool_notes={"webSearch": ("Do not call this for common knowledge you already know, such as geography, history, "
                              "science, books or definitions: answer that at once from what you know. Call it only "
                              "for what changes, such as news, scores and prices, or what you do not know.")},
    instructions=(
        "This request came from a shared speaker in the home, and anyone in the house may be talking. Your answer "
        "is read aloud there, so keep it short, with no lists or links. From this speaker you can talk, answer "
        "questions, search the web, tell the time and the weather, calculate and control lights. Answer common "
        "knowledge directly from what you know, without a search; search only for things that change, such as news, "
        "scores and prices, or that you do not know. You cannot set "
        "timers, alarms or reminders, control the computer, or reach files, email, calendars, notes or past "
        "conversations. When asked for one of those, say you can't do it from this speaker, and never say it was "
        "done."),
)

_POLICIES: Dict[str, RequestPolicy] = {SATELLITE_ORIGIN: SATELLITE_POLICY}


def policy_for(origin: Optional[str]) -> Optional[RequestPolicy]:
    """The limits of a request from ``origin``, or ``None`` for the owner's own requests."""
    return _POLICIES.get(origin) if origin else None


def satellite_place(cfg: Any) -> Optional[str]:
    """Where the speaker of the request in progress is, as the owner wrote it in ``voice_link_location``: ``""``
    when they did not say. ``None`` for the owner's own requests, whose place is this computer's. A speaker may be
    in another town, so it is never assumed to be here."""
    if current_policy() is None:
        return None
    return str(getattr(cfg, "voice_link_location", "") or "").strip()


def current_policy() -> Optional[RequestPolicy]:
    """The limits of the request in progress on this thread, or ``None`` when it has none."""
    return policy_for(request_origin())
