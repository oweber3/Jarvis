"""Background reply path used by the reply engine in a cloud reply mode.

Runs after redaction, pending-confirmation handling and the fast-command path, and replaces the
local planner, router, enrichment and chat loop. Failures are explicit and never fall back to the
local model. See ``bridge.spec.md``.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

from ..debug import debug_log
from ..llm.errors import RequestCancelled
from ..reply.cancellation import EarlyReply, current_cancel, wait_for_approval
from ..utils.redact import redact
from . import runtime
from .modes import PROVIDERS
from .settings import BridgeSettings, bridge_settings, share_private_turn

_MESSAGE_CHARS = 1000
MODE_LABELS = {mode: provider.short_name for mode, provider in PROVIDERS.items()}


def no_images_text(mode: str) -> str:
    return (f"{MODE_LABELS.get(mode, mode)} mode cannot take images, so nothing was sent. Remove the image, "
            "or say \"go local\" or choose Local in the tray to use a local model that can see.")


def build_dialogue_context(dialogue_memory: Any, settings: BridgeSettings) -> List[Dict[str, str]]:
    """Bounded, redacted recent user and assistant messages shared with the bridge.

    Turns kept out of the diary because they quote a private source (the activity log, the user's
    documents, a calendar or email) stay local unless every source they quoted is turned on and shared
    (``share_private_turn``, ``bridge.spec.md``)."""
    return _shared_dialogue(dialogue_memory, settings)[0]


def _shared_dialogue(dialogue_memory: Any, settings: BridgeSettings) -> Tuple[List[Dict[str, str]], FrozenSet[str]]:
    """The dialogue shared with the bridge, and the private sources its shared messages quoted."""
    if not settings.share_recent_dialogue or dialogue_memory is None:
        return [], frozenset()
    limit = settings.recent_dialogue_messages
    if not limit:
        return [], frozenset()
    try:
        messages = (dialogue_memory.get_recent_messages(flag_private=True)
                    if dialogue_memory.has_recent_messages() else [])
    except Exception as exc:
        debug_log(f"dialogue context unavailable: {type(exc).__name__}", "bridge")
        return [], frozenset()
    allowed = [m for m in messages
               if m.get("private") is not True or share_private_turn(settings, m.get("private_sources") or ())]
    if len(allowed) != len(messages):
        debug_log(f"{len(messages) - len(allowed)} private message(s) kept local", "bridge")
    kept = [m for m in allowed
            if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()][-limit:]
    shared = [{"role": m["role"], "content": redact(str(m.get("content") or ""))[:_MESSAGE_CHARS]} for m in kept]
    sources: FrozenSet[str] = frozenset()
    for m in kept:
        if m.get("private") is True:
            sources |= frozenset(m.get("private_sources") or ())
    return shared, sources


def build_desktop_context(cfg: Any, settings: BridgeSettings, origin: str,
                          read_foreground: Callable[[], Any] = lambda: None) -> Dict[str, Any]:
    """The desktop part of a request: the window the user is looking at and Jarvis's own records of
    what it acted on in this conversation, each under its sharing switch, with one reference-data note.

    The foreground is read only when it is shared and the request was made at the PC. No titles, paths
    or content: see ``memory/desktop_referents.spec.md``.

    A shared speaker's request carries nothing of the desktop: only what it is, what it may ask for and where it
    stands (``voice_link/voice_link.spec.md``)."""
    from ..memory import desktop_referents as dr
    from ..tools.request_policy import policy_for, satellite_place
    policy = policy_for(origin)
    if policy is not None:
        return {"shared_speaker_note": policy.instructions, "speaker_place": satellite_place(cfg) or "unknown"}
    desktop: Dict[str, Any] = {}
    if settings.share_foreground_window and origin != "phone":
        foreground = dr.foreground_for_request(read_foreground())
        if foreground is not None:
            desktop["foreground_window"] = foreground
    if settings.share_desktop_referents:
        windows = dr.records_for_request(dr.live_referents(cfg))
        # A record from an opt-in personal source (a smart home device) goes only where that source's own
        # sharing switch lets its tool go.
        from .tools import CLOUD_GATED_TOOLS
        others = dr.others_for_request([
            other for other in dr.live_others(cfg)
            if other.tool not in CLOUD_GATED_TOOLS or other.tool in settings.shared_private_sources])
        if windows:
            desktop["desktop_referents"] = windows
        if others:
            desktop["other_referents"] = others
    if desktop:
        desktop["desktop_referents_note"] = dr.request_note()
    debug_log(f"sharing desktop context: foreground={'foreground_window' in desktop}, "
              f"{len(desktop.get('desktop_referents', []))} window(s), "
              f"{len(desktop.get('other_referents', []))} other(s)", "bridge")
    return desktop


def not_running_text(mode: str) -> str:
    label = MODE_LABELS.get(mode, mode)
    return (f"Background {label} mode is not running. Say \"go local\" or choose Local in the tray "
            "to switch Jarvis to local mode.")


def run_bridge_reply(mode: str, db: Any, cfg: Any, tts: Any, redacted: str, dialogue_memory: Any,
                     language: Optional[str], quiet: bool, deliver: Callable[..., str],
                     origin: Optional[str] = None,
                     read_foreground: Callable[[], Any] = lambda: None,
                     attachments: tuple = (), voice=None) -> Optional[str]:
    """Hand ``redacted`` to the running bridge of ``mode`` and deliver the validated result once.

    ``attachments`` go to the bridge with the request, never into the dialogue; a bridge that takes no
    images refuses a request that carries one, out loud, and sends nothing."""
    service = runtime.get_service()
    if service is None or getattr(service, "mode", mode) != mode:
        debug_log(f"{mode} mode without a running bridge", "bridge")
        return deliver(not_running_text(mode), redacted, cfg, tts, dialogue_memory, quiet)
    if any(a.image is not None for a in attachments) and getattr(service, "accepts_images", False) is not True:
        debug_log(f"{mode} mode takes no images; request not sent", "bridge")
        return deliver(no_images_text(mode), redacted, cfg, tts, dialogue_memory, quiet, error=True)
    extra = {"attachments": tuple(attachments)} if attachments else {}
    settings = bridge_settings(cfg, mode)
    origin = origin or ("chat" if quiet else "voice")
    dialogue, shared_private = _shared_dialogue(dialogue_memory, settings)
    desktop = build_desktop_context(cfg, settings, origin, read_foreground)
    cancel = current_cancel()
    if isinstance(cancel, EarlyReply) and not (
        cancel.mode == mode and origin == "voice"
        and getattr(cfg, "early_cloud_requests", False) is True
    ):
        wait_for_approval()
    if shared_private:
        # A reply built on shared private data is as private as the turn that read it
        # (memory/activity_log.spec.md): out of the diary and the console log.
        from ..memory.activity_log import mark_turn_private
        mark_turn_private(*shared_private)
        debug_log("shared dialogue held private data; reply kept private", "bridge")
    if voice is not None:
        extra["voice"] = voice
    outcome = service.run_request(redacted, dialogue, origin, language, db, quiet, desktop=desktop, **extra)
    debug_log(f"{mode} request outcome: {outcome.kind}" + (f" ({outcome.reason})" if outcome.reason else ""),
              "bridge")
    if outcome.kind == "cancelled":
        if voice is not None and voice.begun:
            raise RequestCancelled()
        return None
    if voice is not None and voice.begun and outcome.kind != "reply":
        return voice.broke_off()
    if not (outcome.text or "").strip():
        return None
    try:
        return deliver(outcome.text, redacted, cfg, tts, dialogue_memory, quiet)
    except RequestCancelled:
        # Stopped before the question was shown: nobody heard it, so a later "yes" must not approve it.
        if outcome.confirmation_id:
            from ..tools.confirmation import get_confirmation_store
            get_confirmation_store().discard_pending(outcome.confirmation_id, "cancelled")
            debug_log("confirmation of a stopped request discarded", "bridge")
        raise
