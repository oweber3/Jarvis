"""The tool surface and answer contract every bridge offers its model.

One host tool, ``jarvis_execute``, runs one allowed Jarvis tool for the request. Its definition
lists the request's allowed-tool snapshot. The final message is an answer object in
``ANSWER_SCHEMA``. See ``bridge.spec.md``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from ..debug import debug_log
from ..documents import runtime as documents_runtime
from ..memory import activity_runtime

EXECUTE_TOOL = "jarvis_execute"
# Local routing helpers, the reply-mode switch and the conversation-ending ``stop`` tool are never
# offered: a cloud model must not widen its own catalogue, move the conversation to another provider
# or end a turn without a reply (dismissals are handled locally before a request reaches a bridge).
ALWAYS_EXCLUDED_TOOLS = frozenset({"toolSearchTool", "refreshMCPTools", "replyMode", "gestureControl", "stop"})
PERSONAL_DATA_TOOLS = frozenset({"logMeal", "fetchMeals", "deleteMeal", "memorySearch"})
# Timers, reminders, lists and notes: offered while the mode's ``share_lists_reminders`` switch is on,
# independently of long-term memory.
LISTS_REMINDERS_TOOLS = frozenset({"scheduleControl", "listControl", "noteControl"})


def _switch(key: str) -> Callable[[Any], bool]:
    return lambda cfg: getattr(cfg, key, False) is True


@dataclass(frozen=True)
class CloudGatedSource:
    """An opt-in personal source. ``shared``: whether cloud modes are offered its tool (only a real
    ``True`` counts). ``enabled``: whether it is turned on. A private turn that quoted it is shared only
    while it is both (``bridge.settings.share_private_turn``)."""
    enabled: Callable[[Any], bool]
    shared: Callable[[Any], bool]


# Every opt-in personal source, by tool name: the name a private turn records as its source
# (``memory.activity_log.mark_turn_private``). Each tool is offered to a cloud model only while its own
# sharing switch allows it, and a turn that quoted any of them is private.
CLOUD_GATED_TOOLS: Dict[str, CloudGatedSource] = {
    "activityLog": CloudGatedSource(enabled=_switch("activity_log_enabled"),
                                    shared=activity_runtime.shared_with_cloud),
    "documentSearch": CloudGatedSource(enabled=documents_runtime.enabled, shared=documents_runtime.shared_with_cloud),
    "calendar": CloudGatedSource(enabled=_switch("calendar_enabled"), shared=_switch("calendar_share_with_cloud")),
    "email": CloudGatedSource(enabled=_switch("email_enabled"), shared=_switch("email_share_with_cloud")),
    # Device names, rooms and states describe the user's home (smarthome/smarthome.spec.md).
    "homeControl": CloudGatedSource(enabled=_switch("smarthome_enabled"), shared=_switch("smarthome_share_with_cloud")),
}
_DESCRIPTION_CHARS = 600
_REQUEST_ID = {"type": "string", "description": "The request ID from the turn input."}
_EXECUTE_DESCRIPTION = ("Run one allowed Jarvis tool for this request. Allowed tools (name: description. "
                        "Arguments: input schema):")
_CATALOGUE_DESCRIPTION = ("Run one allowed Jarvis tool for this request. Set tool_name to one of the allowed "
                          "tools and arguments to match that tool. Each allowed tool's description and "
                          "arguments are the entry of the arguments anyOf whose title is its name.")
_CATALOGUE_ARGUMENTS = "Arguments for tool_name: the anyOf entry titled with that tool's name."

# The turn's final assistant message is the answer Jarvis delivers.
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["completed", "needs_user_input", "failed"]},
        "reply": {"type": "string", "description": "Concise British English answer for the user."},
    },
    "required": ["status", "reply"],
    "additionalProperties": False,
}


@dataclass
class BridgeOutcome:
    # reply | question | awaiting_confirmation | error | cancelled
    kind: str
    text: str = ""
    reason: Optional[str] = None
    # For ``awaiting_confirmation``: the pending confirmation the question belongs to.
    confirmation_id: Optional[str] = None


def execute_input_schema(tools: Dict[str, Dict[str, Any]], *, catalogue: bool = False) -> Dict[str, Any]:
    """The ``jarvis_execute`` input schema. With ``catalogue`` the ``arguments`` schema also carries each
    allowed tool (title = name, its description and input schema), for a client that cuts long tool
    descriptions but passes the input schema whole (see ``execute_catalogue_description``)."""
    tool_name: Dict[str, Any] = {"type": "string", "description": "One of the allowed tools."}
    if tools:
        tool_name["enum"] = list(tools)
    arguments: Dict[str, Any] = {"type": "object", "description": "Arguments matching that tool's input schema."}
    if catalogue and tools:
        arguments["description"] = _CATALOGUE_ARGUMENTS
        arguments["anyOf"] = [{**(entry.get("inputSchema") or {}), "title": name,
                               "description": entry.get("description") or ""}
                              for name, entry in tools.items()]
    return {"type": "object", "properties": {
        "request_id": _REQUEST_ID,
        "tool_name": tool_name,
        "arguments": arguments},
        "required": ["request_id", "tool_name", "arguments"], "additionalProperties": False}


def execute_catalogue_description() -> str:
    """The short ``jarvis_execute`` description that goes with ``execute_input_schema(catalogue=True)``.

    Measured on Claude Code 2.1.288: the model sees only the first 2048 characters of an MCP tool
    description but the whole input schema, so the catalogue belongs in the schema there."""
    return _CATALOGUE_DESCRIPTION


def execute_tool_description(tools: Dict[str, Dict[str, Any]]) -> str:
    """The ``jarvis_execute`` description listing the allowed tools.

    Measured on codex-cli 0.159: the model uses a catalogue it reads in a tool definition, but skips
    tools listed only in the turn text or context, so the catalogue belongs here.
    """
    lines = [_EXECUTE_DESCRIPTION] + [
        f"- {name}: {entry.get('description') or ''} Arguments: "
        f"{json.dumps(entry.get('inputSchema') or {}, ensure_ascii=False, sort_keys=True)}"
        for name, entry in tools.items()]
    return "\n".join(lines)


def build_tool_snapshot(cfg: Any, *, share_long_term_memory: bool, share_lists_reminders: bool,
                        log_tag: str = "bridge") -> Dict[str, Dict[str, Any]]:
    """Tools a bridge may use for one request: name -> description and input schema."""
    from ..tools.registry import BRIDGE_ONLY_TOOLS, BUILTIN_TOOLS, get_cached_mcp_tools
    from ..tools.request_policy import current_policy

    snapshot: Dict[str, Dict[str, Any]] = {}
    for name, tool in (BUILTIN_TOOLS | BRIDGE_ONLY_TOOLS).items():
        personal = name in PERSONAL_DATA_TOOLS or getattr(tool, "personal_data", False) is True
        if name in ALWAYS_EXCLUDED_TOOLS or (personal and share_long_term_memory is not True):
            continue
        if name in LISTS_REMINDERS_TOOLS and not share_lists_reminders:
            continue
        gate = CLOUD_GATED_TOOLS.get(name)
        if gate is not None and not gate.shared(cfg):
            continue
        snapshot[name] = {
            "description": (tool.description or "")[:_DESCRIPTION_CHARS],
            "inputSchema": tool.inputSchema,
        }
    if getattr(cfg, "mcps", None):
        try:
            for name, spec in get_cached_mcp_tools().items():
                if name in BRIDGE_ONLY_TOOLS:
                    continue
                snapshot[name] = {
                    "description": (spec.description or "")[:_DESCRIPTION_CHARS],
                    "inputSchema": spec.inputSchema,
                }
        except Exception as exc:
            debug_log(f"MCP tools unavailable for bridge snapshot: {type(exc).__name__}", log_tag)
    policy = current_policy()
    if policy is not None:   # a shared speaker's request (voice_link/voice_link.spec.md)
        snapshot = policy.visible(snapshot)
        for name, note in policy.tool_notes.items():
            if name in snapshot:
                snapshot[name] = {**snapshot[name], "description": f"{note} {snapshot[name]['description']}"}
    debug_log(f"tool snapshot: {len(snapshot)} tools (memory {share_long_term_memory}, "
              f"lists and reminders {share_lists_reminders})", log_tag)
    return snapshot


def unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields


def parse_answer(text: Any, log_tag: str = "bridge") -> Optional[Tuple[Any, Any]]:
    """``(status, reply)`` from the final message, or None when it is not the answer object."""
    if isinstance(text, dict):
        data = text
    else:
        if not text:
            return None
        try:
            data = json.loads(text, object_pairs_hook=unique_fields)
        except (TypeError, ValueError, RecursionError):
            debug_log("final message is not the answer object", log_tag)
            return None
    if not isinstance(data, dict) or data.keys() != ANSWER_SCHEMA["properties"].keys():
        return None
    if not isinstance(data["reply"], str) or any(0xD800 <= ord(c) <= 0xDFFF for c in data["reply"]):
        return None
    return data.get("status"), data.get("reply")
