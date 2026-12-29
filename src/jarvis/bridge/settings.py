"""Per-mode bridge settings, read from the ``<mode>_*`` configuration keys."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, FrozenSet, Iterable

from .tools import CLOUD_GATED_TOOLS, LISTS_REMINDERS_TOOLS


@dataclass(frozen=True)
class BridgeSettings:
    timeout_sec: float = 90.0
    queue_limit: int = 1
    max_tool_calls: int = 8
    share_recent_dialogue: bool = True
    recent_dialogue_messages: int = 6
    share_desktop_referents: bool = True
    share_foreground_window: bool = True
    share_selected_text: bool = False
    share_long_term_memory: bool = False
    # Timers, reminders, lists and notes: offered to the mode independently of long-term memory.
    share_lists_reminders: bool = True
    # The opt-in sources available to this recipient now. A private turn may be part of the shared
    # recent dialogue only when every source it quoted is one of them; see ``share_private_turn``.
    shared_private_sources: FrozenSet[str] = frozenset()


def _permissions(cfg: Any, mode: str) -> dict:
    """Read saved permissions for a frozen startup configuration, also across processes."""
    from ..config import Settings, read_config_file

    if not isinstance(cfg, Settings):
        return getattr(cfg, "__dict__", {})
    saved = read_config_file()
    if saved.get(f"{mode}_enabled") is not True:
        return {}
    if mode == "api" and saved.get("api_base_url", "") != cfg.api_base_url:
        return {}
    return saved


def memory_shared(cfg: Any, mode: str) -> bool:
    """The saved permission for the current recipient. Missing or unreadable means off."""
    return _permissions(cfg, mode).get(f"{mode}_share_long_term_memory") is True


def bridge_settings(cfg: Any, mode: str) -> BridgeSettings:
    """The bounds and sharing switches of the recipient of this request."""
    from ..config import Settings

    default = BridgeSettings()
    saved = _permissions(cfg, mode)

    def get(name: str) -> Any:
        key = f"{mode}_{name}"
        if name.startswith("share_") or name == "recent_dialogue_messages":
            if isinstance(cfg, Settings) and not saved:
                return False
            return saved.get(key, getattr(default, name, False))
        return getattr(cfg, key, getattr(default, name))

    memory = get("share_long_term_memory") is True
    sources = frozenset(
        tool for tool, source in CLOUD_GATED_TOOLS.items()
        if getattr(cfg, f"{source}_enabled", False) is True
        and saved.get(f"{source}_enabled") is True
        and get(f"share_{source}") is True
    )
    if memory:
        sources = sources | {"memorySearch"}
    return BridgeSettings(
        timeout_sec=float(get("timeout_sec")),
        queue_limit=int(get("queue_limit")),
        max_tool_calls=int(get("max_tool_calls")),
        share_recent_dialogue=get("share_recent_dialogue") is True,
        recent_dialogue_messages=_message_limit(get("recent_dialogue_messages")),
        share_desktop_referents=get("share_desktop_referents") is True,
        share_foreground_window=get("share_foreground_window") is True,
        share_selected_text=get("share_selected_text") is True,
        share_long_term_memory=memory,
        share_lists_reminders=get("share_lists_reminders") is True,
        shared_private_sources=sources,
    )


def _message_limit(value: Any) -> int:
    return min(20, max(0, value)) if type(value) is int else 0


def share_private_turn(settings: BridgeSettings, sources: Iterable[str]) -> bool:
    """Whether a private turn that quoted ``sources`` may reach the cloud model: only when it records at
    least one source and every one is turned on and shared now. An unknown source is never shared."""
    recorded = frozenset(sources)
    allowed = settings.shared_private_sources
    if settings.share_lists_reminders:
        allowed = allowed | LISTS_REMINDERS_TOOLS
    return bool(recorded) and recorded <= allowed
