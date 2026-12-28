"""
Jarvis Voice Assistant Daemon

Main orchestrator that coordinates listening, reply generation, and output.
"""

from __future__ import annotations
import sys
import os
import time
import signal
import threading
import contextlib
import dataclasses

# Fix OpenBLAS threading crash in bundled apps (must be before numpy imports)
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
os.environ.setdefault('MKL_NUM_THREADS', '1')
os.environ.setdefault('OMP_NUM_THREADS', '1')

# Fix Windows console encoding for Unicode/emoji characters
# Skip in bundled mode (frozen) - encoding is handled by desktop_app.py
if sys.platform == 'win32' and not getattr(sys, 'frozen', False):
    try:
        import io
        # Only wrap the real console streams. Test harnesses (pytest) and
        # embedding code replace sys.stdout/sys.stderr with their own capture
        # objects; wrapping those detaches and closes their buffers, which
        # corrupts output capture for the rest of the process.
        if (sys.stdout is sys.__stdout__ and hasattr(sys.stdout, 'buffer')
                and hasattr(sys.stdout.buffer, 'write')):
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
        if (sys.stderr is sys.__stderr__ and hasattr(sys.stderr, 'buffer')
                and hasattr(sys.stderr.buffer, 'write')):
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
    except Exception:
        pass

from typing import Iterable, Optional

from .config import load_settings
from .memory.db import Database
from .memory.conversation import DialogueMemory, update_diary_from_dialogue_memory
from .output.tts import create_tts_engine
from .smarthome import service as smarthome_service
from .tools.registry import (start_mcp_discovery, configure_windows_tools, configure_reply_mode_tool,
                             configure_activity_log_tool, configure_tv_tool, configure_screen_tool,
                             configure_gesture_tool, configure_document_search_tool,
                             configure_apple_music_tool, configure_calendar_tool, configure_email_tool,
                             configure_home_tool)
from .assistant_state import AssistantState, set_state
from .extensions import load_extensions
from .gestures import window_snap_service
from .debug import debug_log
from .llm.errors import RequestCancelled
from .listening.listener import VoiceListener
from .utils.location import get_location_context, is_location_available

# Global instances for coordination between modules
_global_dialogue_memory: Optional[DialogueMemory] = None
_global_stop_requested: bool = False
_global_stop_event = threading.Event()  # set with _global_stop_requested, so the idle main loop wakes at once
_warm_profile_graph_listener = None  # registered callback, kept for shutdown unregister
_global_tts_engine = None  # TTS engine reference for face animation polling
_global_dictation_engine = None  # Dictation engine reference for history UI
# Config + DB booted by main(). Shared by the voice listener and the text-chat
# submission path so voice and text are one conversation against one store.
_global_cfg = None
_global_db = None

# Shutdown budget for the whole diary update: every summary batch, embedding and the graph
# update together (shorter than normal to allow reasonable quit time). Desktop app's
# stop_daemon() should wait at least this long + buffer.
SHUTDOWN_DIARY_TIMEOUT_SEC = 45.0

# Callbacks for desktop app to receive diary update progress
# Set by desktop app before calling request_stop()
_diary_update_callbacks: dict = {
    "on_token": None,  # Callable[[str], None] - called for each LLM token
    "on_status": None,  # Callable[[str], None] - called for status updates
    "on_chunks": None,  # Callable[[List[str]], None] - called with pending chunks
    "on_complete": None,  # Callable[[bool], None] - called when done (success/fail)
}

# One query at a time: voice and text share this lock so they cannot race the
# dialogue memory. Held for the duration of a single reply-engine run.
_chat_query_lock = threading.Lock()

# An owner Stop also reaches the current bridge and routine. Keep that short lookup and
# cancellation together with respect to handing the query lock to the next request.
query_handoff = threading.RLock()

# Per-query cancellation flag for the text-chat path. Set by
# ``cancel_active_chat_query`` (the chat window's Stop button), checked by the
# chat worker after ``run_reply_engine`` returns so the reply is dropped
# instead of displayed. This is distinct from ``request_stop`` (daemon
# lifecycle shutdown) — cancelling a chat query must not tear down the voice
# assistant.
_chat_cancel_event: Optional[threading.Event] = None

# Chat IPC protocol prefixes - desktop app intercepts lines starting with these.
# __CHAT__:        daemon -> desktop (event stream, mirrors DIARY_IPC_PREFIX)
# __CHAT_QUERY__:  desktop -> daemon (query submission, read from stdin)
CHAT_IPC_PREFIX = "__CHAT__:"
CHAT_QUERY_IPC_PREFIX = "__CHAT_QUERY__:"
# Cancellation travels the same way a submission does. In subprocess
# mode the query runs here, in the daemon, whose module globals are a
# different instance from the desktop app's: calling the cancel
# function over there sets a flag nobody in this process reads.
CHAT_CANCEL_IPC_PREFIX = "__CHAT_CANCEL__"
# Session control (subprocess mode): new session (bare line), rewind to a
# typed message and regenerate its reply, and restore an archived session.
# All operate on the daemon's shared dialogue memory, which is where the
# conversation actually lives.
CHAT_NEW_SESSION_IPC_PREFIX = "__CHAT_NEW_SESSION__"
CHAT_REWIND_IPC_PREFIX = "__CHAT_REWIND__:"
CHAT_RESTORE_IPC_PREFIX = "__CHAT_RESTORE__:"
# Tray click (subprocess mode): wake as if the wake word were spoken.
WAKE_IPC_PREFIX = "__WAKE__"
# Reply mode (subprocess mode): the tray asks for a switch with ``{"mode": ...}``; the daemon reports
# the active and allowed modes with a ``state`` event after start-up and after every switch.
REPLY_MODE_IPC_PREFIX = "__REPLY_MODE__:"
REPLY_MODE_EVENT_PREFIX = "__REPLY_MODE_STATE__:"
# Activity log (subprocess mode): the tray asks to pause, resume or delete the history with
# ``{"action": "pause" | "resume" | "delete"}``.
ACTIVITY_IPC_PREFIX = "__ACTIVITY__:"
# Web chat (subprocess mode): once the server is up the daemon tells the desktop app its port and the
# identity token the server proves it holds, so the chat window never shows another program on the port.
WEB_CHAT_EVENT_PREFIX = "__WEB_CHAT__:"
# Daemon -> desktop app: the assistant state after each change, e.g. ``__ASSISTANT_STATE__:listening``.
ASSISTANT_STATE_IPC_PREFIX = "__ASSISTANT_STATE__:"
# Settings requests document index rebuilding or deletion.
DOCUMENTS_IPC_PREFIX = "__DOCUMENTS__:"

# The running voice listener, so a wake request can reach it.
_global_voice_listener = None


def request_stop() -> None:
    """Request the daemon to stop gracefully."""
    global _global_stop_requested
    _global_stop_requested = True
    _global_stop_event.set()


def _clear_stop_request() -> None:
    """Forget an earlier stop request, so a new run (or an in-process restart) starts fresh."""
    global _global_stop_requested
    _global_stop_requested = False
    _global_stop_event.clear()


def _wait_for_stop(timeout_sec: float) -> bool:
    """Idle for up to ``timeout_sec``, waking at once on a stop request. True when a stop was requested."""
    _global_stop_event.wait(timeout_sec)
    return _global_stop_requested


def _stop_side_by_side(steps: dict, timeout_sec: float) -> None:
    """Run independent shutdown steps at the same time and wait for them, at most ``timeout_sec`` in all.

    A step that raises is logged and does not keep the others from running. A step still running at the
    deadline is left to finish in its daemon thread, so a wedged helper never holds up the quit.
    """
    threads = []
    for name, step in steps.items():
        def _run(name=name, step=step) -> None:
            try:
                step()
            except Exception as exc:
                debug_log(f"shutdown step '{name}' failed: {type(exc).__name__}: {exc}", "jarvis")
        thread = threading.Thread(target=_run, name=f"shutdown-{name}", daemon=True)
        thread.start()
        threads.append((name, thread))
    deadline = time.monotonic() + timeout_sec
    for name, thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            debug_log(f"shutdown step '{name}' still running after {timeout_sec}s; continuing", "jarvis")


def _stop_in_order(steps) -> None:
    """Run shutdown steps one after another; a step that raises is logged and never skips the rest, so the
    diary pass, the engine stop (MCP, bridge and TTS children) and ``db.close()`` always run."""
    for name, step in steps:
        try:
            step()
        except Exception as exc:
            debug_log(f"shutdown step '{name}' failed: {type(exc).__name__}", "jarvis")


# How long after the microphone check begins the voice waits for it: just above the check's own 5 s timeout.
MICROPHONE_CHECK_WINDOW_SEC = 6.0
# Longest the voice waits in all, for a device listing that never reaches the check.
MICROPHONE_CHECK_SAFETY_CAP_SEC = 30.0


def _start_listener_then_tts(listener, tts, check_window_sec: float, safety_cap_sec: float) -> None:
    """Start the voice listener, then load the voice on this thread while Whisper loads on the listener's.

    The voice waits for the listener's microphone check first: a DLL load racing that check can deadlock on
    the Windows loader lock. The wait lasts while the listener is alive and, once the check has begun, at most
    ``check_window_sec`` from that moment (so a slow device listing before it never shortens it); a check that
    hangs past its own 5 s timeout is given up on, as the listener does before loading Whisper.
    ``safety_cap_sec`` bounds the whole wait. Loading the voice on the starting thread also keeps voice
    outputs' ``warm`` there (extensions/extensions.spec.md). A reply that arrives while the voice is still
    loading waits for it (the engines' start lock).
    """
    listener.start()
    if tts is None:
        return
    started = time.monotonic()
    reason = "check over"
    while not listener.wait_until_microphone_checked(0.05):
        now = time.monotonic()
        check_started = listener.microphone_check_started_at()
        if not listener.is_alive():
            reason = "listener ended"
            break
        if check_started is not None and now - check_started >= check_window_sec:
            reason = f"check still running after {check_window_sec}s"
            break
        if now - started >= safety_cap_sec:
            reason = f"no check after {safety_cap_sec}s"
            break
    debug_log(f"loading the voice alongside speech recognition ({reason}, waited {time.monotonic() - started:.2f}s)",
              "jarvis")
    tts.start()
    debug_log(f"voice loaded alongside speech recognition in {time.monotonic() - started:.2f}s", "jarvis")


# Margin over the slowest engine's own worst case when stopping them together.
ENGINE_STOP_MARGIN_SEC = 2.0
# The Codex child's worst case: 5 s to exit, then terminate and kill at 2 s each. TTS is quicker.
_REPLY_BRIDGE_STOP_WORST_CASE_SEC = 9.0


def _engine_stop_timeout_sec() -> float:
    """Bound for stopping TTS, the MCP runtime and the reply bridge together: above each one's own worst
    case, so none is given up on before it has ended its child processes."""
    from .tools.external.mcp_runtime import SHUTDOWN_WORST_CASE_SEC as mcp_worst_case

    return max(mcp_worst_case, _REPLY_BRIDGE_STOP_WORST_CASE_SEC) + ENGINE_STOP_MARGIN_SEC


def _stop_engines_side_by_side(tts) -> None:
    """Stop the TTS engine, the persistent MCP sessions and the reply bridge at the same time.

    They share nothing (each owns its own child process or thread), so stopping them one after
    another only added their waits together.
    """
    from .bridge import modes as reply_modes
    from .tools.external.mcp_runtime import shutdown_runtime

    steps = {"mcp": shutdown_runtime, "reply-bridge": reply_modes.stop}
    if tts is not None:
        steps["tts"] = tts.stop
    started = time.monotonic()
    _stop_side_by_side(steps, timeout_sec=_engine_stop_timeout_sec())
    debug_log(f"engines stopped side by side in {time.monotonic() - started:.2f}s", "jarvis")


def set_diary_update_callbacks(
    on_token=None,
    on_status=None,
    on_chunks=None,
    on_complete=None,
) -> None:
    """
    Set callbacks for diary update progress during shutdown.

    These are used by the desktop app to show a live diary update dialog.

    Args:
        on_token: Called with each LLM token as it's generated
        on_status: Called with status messages
        on_chunks: Called with the list of pending conversation chunks
        on_complete: Called when diary update completes (bool = success)
    """
    global _diary_update_callbacks
    _diary_update_callbacks["on_token"] = on_token
    _diary_update_callbacks["on_status"] = on_status
    _diary_update_callbacks["on_chunks"] = on_chunks
    _diary_update_callbacks["on_complete"] = on_complete


def get_pending_diary_chunks() -> list:
    """Get pending conversation chunks from dialogue memory (for UI display only).

    Uses ``get_pending_chunks()`` which discards the atomic snapshot timestamp.
    Do not use the result of this function to drive diary saves — the actual
    save path goes through ``update_diary_from_dialogue_memory``, which calls
    ``get_pending_chunks_with_snapshot()`` internally.
    """
    global _global_dialogue_memory
    if _global_dialogue_memory is None:
        return []
    return _global_dialogue_memory.get_pending_chunks()


def get_hot_window_messages() -> list:
    """Return the turns in context (the hot window and any kept turns) as
    ``[{"role": "user"|"assistant", "content": str}, ...]``.

    The chat window seeds its transcript from this on first open so a user who
    has been talking by voice sees recent turns instead of a blank panel. The
    content is already redacted (redaction runs before a turn is added to the
    dialogue memory), so this never leaks raw sensitive input. Returns an empty
    list when the daemon has not booted or the hot window is empty.
    """
    if _global_dialogue_memory is None:
        return []
    return _global_dialogue_memory.get_recent_messages()


def get_dialogue_memory():
    """The shared dialogue memory, or ``None`` before the daemon has booted (phone access mirrors it)."""
    return _global_dialogue_memory


def get_settings():
    """The daemon's settings, or ``None`` before it has booted (the web chat reads the local model from it)."""
    return _global_cfg


def is_query_running() -> bool:
    """True while a voice or text query holds the reply engine."""
    return _chat_query_lock.locked()


def new_chat_session() -> bool:
    """Start a fresh conversation: clear the shared dialogue memory.

    Voice and text share this memory, so a new session resets both. The
    previous conversation is not lost anywhere else — the chat window
    keeps an in-memory archive of its transcript for the session list.
    Nothing is written to disk. Returns False when a query is currently
    running (the engine appends its turns after we clear, resurrecting
    the conversation); the caller should retry after the query finishes.
    """
    global _global_dialogue_memory
    if _global_dialogue_memory is None:
        return False
    if not _chat_query_lock.acquire(blocking=False):
        debug_log("new chat session rejected: a query is in flight", "chat")
        return False
    try:
        _global_dialogue_memory.clear()
        return True
    finally:
        _chat_query_lock.release()


def set_chat_messages(messages: list) -> bool:
    """Restore an archived session into the shared dialogue memory.

    Used when the chat window switches back to a session from its
    in-memory list. Redaction is applied here, on the daemon side, so the
    diary (written at session end from this memory) never sees raw user
    text even if the window's archive holds it. Returns False when a
    query is currently running (see ``new_chat_session``).
    """
    global _global_dialogue_memory
    if _global_dialogue_memory is None:
        return False
    if not _chat_query_lock.acquire(blocking=False):
        debug_log("chat restore rejected: a query is in flight", "chat")
        return False
    try:
        from .utils.redact import redact

        scrubbed = []
        for m in messages:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            content = m.get("content")
            if isinstance(role, str) and isinstance(content, str) and role in ("user", "assistant"):
                scrubbed.append({"role": role, "content": redact(content)})
        _global_dialogue_memory.set_messages(scrubbed)
        return True
    finally:
        _chat_query_lock.release()


def switch_chat_conversation(messages: list) -> Optional[float]:
    """Replace the shared conversation with a web chat's history (opening or starting a chat).

    The outgoing turns the diary has not seen get a diary pass of their own on a worker
    thread, so nothing is lost and the switch does not wait for the summary. The incoming
    turns are redacted and count as already summarised. Turns flagged ``"diary": False``
    stay private, with the ``private_sources`` they quoted (unknown when missing). Returns the cursor for ``DialogueMemory.messages_after`` (every turn stored
    after the swap is newer than it), or None, changing nothing, when a query is running or
    the daemon has not booted.
    """
    dm = _global_dialogue_memory
    if dm is None:
        return None
    if not _chat_query_lock.acquire(blocking=False):
        debug_log("chat switch rejected: a query is in flight", "chat")
        return None
    try:
        from .utils.redact import redact

        outgoing = dm.detach_unsaved()
        incoming = []
        for m in messages:
            if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
                turn = {"role": m["role"], "content": redact(m["content"])}
                if m.get("diary") is False:
                    turn["diary"] = False
                    sources = m.get("private_sources")
                    if isinstance(sources, (list, tuple)):
                        turn["private_sources"] = [str(s) for s in sources]
                incoming.append(turn)
        cursor = dm.set_messages(incoming, saved=True)
    finally:
        _chat_query_lock.release()
    if outgoing.has_pending_chunks():
        _flush_detached_conversation(outgoing)
    return cursor


@dataclasses.dataclass(frozen=True)
class LocalModelResult:
    ok: bool
    model: str  # the local chat model in use after the call
    reason: Optional[str] = None  # already | not_ready | unsupported_provider | not_offered | busy | not_installed | save_failed


def set_local_chat_model(model: str) -> LocalModelResult:
    """Make ``model`` the local chat model for the whole assistant, voice included.

    Only a model Jarvis offers (``OFFERED_CHAT_MODELS``) that the runtime reports as installed is
    accepted, and only on the Ollama provider. The daemon's settings, the voice listener's and the
    reply-mode registry's are replaced, the choice is saved, the new model is warmed and the old
    one released unless another role shares it. Refused while a query runs.
    """
    cfg = _global_cfg
    if cfg is None:
        return LocalModelResult(False, "", "not_ready")
    current = str(getattr(cfg, "llm_chat_model", "") or "")
    if getattr(cfg, "llm_provider", "ollama") != "ollama":
        return LocalModelResult(False, current, "unsupported_provider")
    wanted = str(model or "").strip()
    if wanted and wanted == current:
        return LocalModelResult(True, current, "already")
    from .config import OFFERED_CHAT_MODELS
    if wanted not in OFFERED_CHAT_MODELS:
        return LocalModelResult(False, current, "not_offered")
    if not _chat_query_lock.acquire(blocking=False):
        debug_log("local model switch rejected: a query is in flight", "chat")
        return LocalModelResult(False, current, "busy")
    try:
        from . import config as config_module, llm
        backend = llm.get_llm_backend(cfg)
        if wanted not in backend.list_models():
            return LocalModelResult(False, current, "not_installed")
        if not config_module.update_config_values({"ollama_chat_model": wanted}):
            return LocalModelResult(False, current, "save_failed")
        updated = dataclasses.replace(cfg, llm_chat_model=wanted, ollama_chat_model=wanted)
        _adopt_settings(updated)
    finally:
        _chat_query_lock.release()
    debug_log("local chat model switched", "chat")
    print(f"🧠 Local chat model: {wanted}", flush=True)
    threading.Thread(target=_swap_resident_models, args=(backend, cfg, updated, current), daemon=True,
                     name="local-model-swap").start()
    return LocalModelResult(True, wanted, None)


def _adopt_settings(updated) -> None:
    """Use ``updated`` as the settings of the running daemon, the voice listener and the reply-mode registry."""
    global _global_cfg
    _global_cfg = updated
    listener = _global_voice_listener
    if listener is not None:
        listener.cfg = updated
    from .bridge import modes
    modes.update_cfg(updated)


@dataclasses.dataclass(frozen=True)
class CloudModelResult:
    ok: bool
    reason: Optional[str] = None  # already | not_ready | not_cloud | not_offered | effort_unsupported | busy | save_failed
    mode: str = ""
    model: str = ""
    effort: str = ""


_CLOUD_KEYS = {"codex": ("codex_model", "codex_reasoning_effort"), "claude": ("claude_model", "claude_effort")}


def set_cloud_model(model: str, effort: Optional[str] = None) -> CloudModelResult:
    """Make ``model`` (and ``effort``) the choice of the active Claude or Codex reply mode, voice included.

    Only a model the bridge reported, with an effort that model offers, is accepted (an omitted effort keeps
    the current one when the model offers it, otherwise the model's default). It is saved, applied to the
    daemon's, the listener's and the bridge's settings, and checked again by the bridge in the background.
    Refused while a query runs. See ``webchat/webchat.spec.md``, Models.
    """
    cfg = _global_cfg
    if cfg is None:
        return CloudModelResult(False, "not_ready")
    from .bridge import modes, runtime as bridge_runtime
    from .bridge.model_catalog import choose_effort
    mode = modes.active_mode()
    if mode not in _CLOUD_KEYS:
        return CloudModelResult(False, "not_cloud")
    service = bridge_runtime.get_service()
    available = service.available_models() if service is not None else []
    if not available:
        return CloudModelResult(False, "not_ready", mode)
    entry = next((m for m in available if m.id == model), None)
    if entry is None:
        return CloudModelResult(False, "not_offered", mode)
    model_key, effort_key = _CLOUD_KEYS[mode]
    if effort is None:
        chosen = choose_effort(entry, getattr(cfg, effort_key, None)) or ""
    elif (any(e.id == effort for e in entry.efforts) if entry.efforts else effort == ""):
        chosen = effort
    else:
        return CloudModelResult(False, "effort_unsupported", mode, entry.id)
    if model == getattr(cfg, model_key, None) and chosen == getattr(cfg, effort_key, None):
        return CloudModelResult(True, "already", mode, model, chosen)
    if not _chat_query_lock.acquire(blocking=False):
        debug_log("cloud model switch rejected: a query is in flight", "chat")
        return CloudModelResult(False, "busy", mode)
    try:
        from . import config as config_module
        updated = dataclasses.replace(cfg, **{model_key: model, effort_key: chosen})
        if not service.reconfigure(updated):
            return CloudModelResult(False, "busy", mode)
        if not config_module.update_config_values({model_key: model, effort_key: chosen}):
            service.reconfigure(cfg)
            return CloudModelResult(False, "save_failed", mode)
        _adopt_settings(updated)
    finally:
        _chat_query_lock.release()
    modes.recheck_active()
    debug_log("cloud model settings switched", "chat")
    print(f"🧠 {modes.LABELS[mode]} model: {model}" + (f" ({chosen} effort)" if chosen else ""), flush=True)
    return CloudModelResult(True, None, mode, model, chosen)


def _swap_resident_models(backend, before, after, old_model: str) -> None:
    """Load the new chat model and unload the old one when nothing else uses it."""
    from .llm.tiers import Tier, resolve_model
    try:
        from .bridge import modes
        if modes.active_mode() == modes.LOCAL:
            backend.warm_up(after.llm_chat_model, timeout_sec=60.0)
            still_used = {resolve_model(after, Tier.FAST), resolve_model(after, Tier.TOOL),
                          str(getattr(after, "embedding_model", "") or "")}
            if old_model and old_model not in still_used and backend.release(old_model):
                print(f"  🧹 Unloaded local model '{old_model}'", flush=True)
    except Exception as exc:
        debug_log(f"local model swap failed: {type(exc).__name__}", "chat")


def _flush_detached_conversation(detached) -> None:
    """Summarise turns detached from the shared memory into the diary, off the calling thread."""
    cfg, db = _global_cfg, _global_db

    def _run() -> None:
        try:
            update_diary_from_dialogue_memory(
                db=db, dialogue_memory=detached, cfg=cfg,
                source_app="stdin" if getattr(cfg, "use_stdin", False) else "voice",
                voice_debug=getattr(cfg, "voice_debug", False),
                timeout_sec=getattr(cfg, "llm_chat_timeout_sec", 30.0),
                force=True, thinking=getattr(cfg, "llm_thinking_enabled", False))
        except Exception as exc:
            debug_log(f"diary pass for a closed chat failed: {type(exc).__name__}", "chat")

    threading.Thread(target=_run, name="jarvis-chat-diary", daemon=True).start()


# Diary IPC protocol prefix - desktop app intercepts lines starting with this
DIARY_IPC_PREFIX = "__DIARY__:"

# The first console line of every typed request and every announcement, followed by its origin and nothing
# else, printed before anything that carries conversation. Readers of the console output (the desktop app's
# issue report) end the start-up section at it; voice turns start with the listener's ``📝 Heard:`` line.
TURN_LINE_PREFIX = "💬 Turn: "


def _emit_ipc_event(prefix: str, event_type: str, data, debug_tag: str) -> None:
    """Emit a JSON IPC event line to stdout for the desktop app (subprocess mode).

    Shared by the diary and chat event emitters. Builds ``{"type", "data"}``,
    prints ``{prefix}{json}`` with flush, skips debug logging for ``token``
    events to avoid spam, and swallows+logs emit errors so a bad payload never
    crashes the worker.
    """
    import json
    try:
        event = {"type": event_type, "data": data}
        line = f"{prefix}{json.dumps(event)}"
        print(line, flush=True)
        if event_type != "token":  # Don't spam for tokens
            debug_log(f"IPC event emitted: {event_type}", debug_tag)
    except Exception as e:
        debug_log(f"IPC emit error: {e}", debug_tag)


def _emit_diary_event(event_type: str, data) -> None:
    """Emit a diary update event to stdout for IPC with the desktop app.

    Used in subprocess mode where callbacks aren't available. The desktop app
    intercepts these lines and forwards them to the diary dialog.

    Args:
        event_type: One of "chunks", "token", "status", "complete"
        data: Event payload (list for chunks, str for token/status, bool for complete)
    """
    _emit_ipc_event(DIARY_IPC_PREFIX, event_type, data, "diary_ipc")


def _emit_chat_event(event_type: str, data) -> None:
    """Emit a chat event to stdout for IPC with the desktop app (subprocess mode).

    The payload never carries unredacted user text: the caller passes the
    already-redacted query to the ``start`` event.
    """
    _emit_ipc_event(CHAT_IPC_PREFIX, event_type, data, "chat_ipc")


def _desktop_owns_stdio() -> bool:
    """Whether the desktop app started this daemon and reads its stdout and writes its stdin.

    The desktop app sets ``JARVIS_STDIN_IPC=1`` for its daemon subprocess. A bundled app runs the daemon
    in its own process instead, and a daemon started from a console has nobody on the other end.
    """
    return not getattr(sys, "frozen", False) and os.environ.get("JARVIS_STDIN_IPC") == "1"


def _write_stdout_line(line: str) -> None:
    print(line, flush=True)


def _emit_assistant_state(state: AssistantState) -> None:
    _write_stdout_line(f"{ASSISTANT_STATE_IPC_PREFIX}{state.value}")


def open_assistant_state_channel():
    """Start this run asleep and, when the desktop app started this daemon, send it every state change.

    A run starting asleep means the state a previous in-process run left behind never swallows this run's
    first change. Returns a function that stops sending and leaves the state asleep.
    """
    from . import assistant_state
    set_state(AssistantState.ASLEEP)
    unsubscribe = assistant_state.subscribe(_emit_assistant_state) if _desktop_owns_stdio() else None
    debug_log(f"assistant state channel opened (desktop pipe: {unsubscribe is not None})", "state")

    def close() -> None:
        set_state(AssistantState.ASLEEP)
        if unsubscribe is not None:
            unsubscribe()

    return close


def _emit_confirmed_chat_event(reply: str) -> None:
    """Forward a confirmed typed action's (redacted) outcome to the desktop chat (subprocess mode)."""
    _emit_chat_event("confirmed", reply)


# The dialog presenter that asks the desktop app over the pipes (subprocess mode only).
_pipe_dialog_presenter = None


def install_desktop_confirmations() -> None:
    """Show desktop confirmation dialogs through the desktop app when it started this daemon.

    Does nothing for a daemon nobody is listening to (dialog actions stay refused) and in the bundled
    app, which registers its own in-process dialog.
    """
    global _pipe_dialog_presenter
    if not _desktop_owns_stdio():
        debug_log("desktop confirmations: no desktop app on the pipes, dialog actions stay refused", "safety")
        return
    from .tools.confirmation import set_dialog_callback
    from .tools.confirmation_pipe import PipeDialogPresenter
    _pipe_dialog_presenter = PipeDialogPresenter(_write_stdout_line)
    set_dialog_callback(_pipe_dialog_presenter)
    add_chat_result_listener(_emit_confirmed_chat_event)
    debug_log("desktop confirmations: dialogs are shown by the desktop app over the pipes", "safety")


def uninstall_desktop_confirmations() -> None:
    """Stop asking the desktop app; a dialog still waiting is dropped (and so declined)."""
    global _pipe_dialog_presenter
    if _pipe_dialog_presenter is None:
        return
    from .tools.confirmation import get_dialog_callback, set_dialog_callback
    if get_dialog_callback() is _pipe_dialog_presenter:
        set_dialog_callback(None)
    remove_chat_result_listener(_emit_confirmed_chat_event)
    _pipe_dialog_presenter = None


def announce_web_chat(server) -> None:
    """Tell the desktop app which port the web chat serves and the server's identity token.

    Only when the desktop app started this daemon: its stdout goes nowhere else. A console run prints
    no token.
    """
    if server is None or not _desktop_owns_stdio():
        return
    _emit_ipc_event(WEB_CHAT_EVENT_PREFIX, "ready",
                    {"port": server.port, "token": server.identity_token}, "webchat")


def handle_confirm_answer_stdin_line(line: str) -> bool:
    """Apply a ``__CONFIRM_ANSWER__:`` line from the desktop app (subprocess mode).

    True when the line was an answer (even one that is unusable or for no open dialog), False otherwise.
    """
    from .tools.confirmation import get_dialog_callback
    from .tools.confirmation_pipe import CONFIRM_ANSWER_IPC_PREFIX, PipeDialogPresenter
    if not line.startswith(CONFIRM_ANSWER_IPC_PREFIX):
        return False
    presenter = get_dialog_callback()
    if not isinstance(presenter, PipeDialogPresenter):
        debug_log("desktop confirmation answer ignored: no dialog was asked for", "safety")
        return True
    return presenter.handle_answer_line(line)


def _notify_chat(event_type: str, data, *, callbacks: dict, use_ipc: bool) -> None:
    """Dispatch a chat event to per-call callbacks and/or the IPC stream.

    ``callbacks`` is the dict of caller-supplied callables (``on_start`` etc.),
    not a module global. ``busy`` takes no argument; all others take ``data``.
    """
    callback_map = {
        "rewind": "on_rewind",
        "start": "on_start",
        "token": "on_token",
        "tool": "on_tool_call",
        "complete": "on_complete",
        "busy": "on_busy",
    }
    callback_name = callback_map.get(event_type)
    if callbacks and callback_name:
        cb = callbacks.get(callback_name)
        if cb is not None:
            try:
                if event_type == "busy":
                    cb()
                else:
                    cb(data)
            except Exception:
                pass
    if use_ipc:
        _emit_chat_event(event_type, data)


_chat_result_listeners: list = []
_chat_result_listeners_lock = threading.Lock()


def add_chat_result_listener(callback) -> None:
    """Register a chat view's receiver for confirmed-action results.

    ``callback(reply: str)`` fires from the confirmed-action worker thread, so
    the desktop app passes a Qt signal emitter and the UI update happens on the
    main thread. Every registered view receives each result.
    """
    with _chat_result_listeners_lock:
        if callback not in _chat_result_listeners:
            _chat_result_listeners.append(callback)


def remove_chat_result_listener(callback) -> None:
    """Unregister a receiver added by ``add_chat_result_listener``; unknown receivers are ignored."""
    with _chat_result_listeners_lock:
        if callback in _chat_result_listeners:
            _chat_result_listeners.remove(callback)


def deliver_chat_confirmed_result(reply: str, success: Optional[bool], private_sources: Iterable[str] = ()) -> None:
    """Report the outcome of a confirmed action that text chat requested.

    The redacted outcome joins the shared conversation (so follow-up questions
    see it) and is forwarded to the chat UI. It is never spoken. An outcome that
    quoted ``private_sources`` is stored as a private turn (out of the diary).
    """
    from .utils.redact import redact
    safe_reply = redact(reply)
    private = frozenset(private_sources)
    dm = _global_dialogue_memory
    if dm is not None:
        try:
            dm.add_message("assistant", safe_reply, diary=not private, private_sources=private)
        except Exception as exc:
            debug_log(f"recording confirmed chat result failed: {exc}", "chat")
    with _chat_result_listeners_lock:
        listeners = list(_chat_result_listeners)
    for callback in listeners:
        try:
            callback(safe_reply)
        except Exception as exc:
            # e.g. the window's signal bridge was destroyed during shutdown
            debug_log(f"chat result delivery failed: {exc}", "chat")


def deliver_announcement(text: str, *, private_sources: Iterable[str] = ()) -> None:
    """Say something Jarvis brings up on its own (a timer, alarm, reminder or scheduled routine).

    Printed to the console, recorded in the shared conversation (so "what was that?" works), shown in
    the chat (bundled listeners, or a ``notice`` IPC event in subprocess mode) and spoken through the
    voice listener's reply path, so stop and barge-in cut it like any reply. Without a listener the TTS
    engine speaks it directly.

    An announcement that quoted ``private_sources`` (a scheduled briefing that read a calendar, email,
    documents or the activity log) is a private turn, as a reply that quoted them would be: stored out of
    the diary with its sources, and withheld from the console log."""
    from .utils.redact import redact
    safe = redact(text or "").strip()
    if not safe:
        return
    private = frozenset(private_sources)
    print(f"{TURN_LINE_PREFIX}announcement", flush=True)
    from .memory.activity_log import withheld_from_console
    print("⏰ 🔒 Announcement withheld from the log (it quotes private data)."
          if withheld_from_console(private) else f"⏰ {safe}", flush=True)
    dm = _global_dialogue_memory
    if dm is not None:
        try:
            dm.add_message("assistant", safe, diary=not private, private_sources=private)
        except Exception as exc:
            debug_log(f"recording announcement failed: {type(exc).__name__}", "scheduler")
    with _chat_result_listeners_lock:
        listeners = list(_chat_result_listeners)
    for callback in listeners:
        try:
            callback(safe)
        except Exception as exc:
            debug_log(f"announcement chat delivery failed: {type(exc).__name__}", "scheduler")
    if _stdin_ipc_enabled():
        _emit_chat_event("notice", safe)
    listener = _global_voice_listener
    tts = _global_tts_engine
    try:
        if listener is not None:
            listener.speak_announcement(safe)
        elif tts is not None and getattr(tts, "enabled", False):
            tts.speak(safe)
    except Exception as exc:
        debug_log(f"announcement not spoken: {type(exc).__name__}", "scheduler")


def install_chat_result_delivery() -> None:
    """Route chat-origin confirmed-action results to ``deliver_chat_confirmed_result``."""
    from .tools.confirmation import ORIGIN_CHAT, set_result_handler
    set_result_handler(deliver_chat_confirmed_result, origin=ORIGIN_CHAT)


@contextlib.contextmanager
def query_lock():
    """Context manager that acquires the shared voice+text query lock (blocking).

    Used by the voice path so a voice query waits for any in-flight text query
    to finish before running ``run_reply_engine`` against the shared dialogue
    memory. The text path uses a non-blocking acquire (reject-with-busy) in
    ``submit_text_query``; the voice path blocks because voice queries should
    not be silently dropped when text is running.
    """
    _chat_query_lock.acquire()
    try:
        yield
    finally:
        with query_handoff:
            _chat_query_lock.release()


def cancel_active_chat_query() -> None:
    """Cancel the in-flight text-chat query, if any.

    Sets the per-query cancellation flag so the chat worker drops the reply
    when ``run_reply_engine`` returns. Distinct from ``request_stop`` (full
    daemon shutdown): this does not stop the voice listener, save the diary,
    or close the database. Used by the chat window's Stop button.
    """
    from .bridge import runtime as bridge_runtime
    from .routines import runner as routine_runner
    with query_handoff:
        event = _chat_cancel_event
        routine_runner.stop_running()
        if event is None:
            bridge_runtime.cancel_active_request("stop")
    if event is not None:
        cancel_text_query(event)
        debug_log("chat query cancellation requested", "chat")


def cancel_text_query(event: threading.Event) -> None:
    """Cancel the one query that was submitted with ``event``, and nothing else.

    ``cancel_active_chat_query`` is the owner's Stop: it also ends whatever else is running, a routine
    included. A voice satellite that gives up waiting may only end its own request."""
    from .reply.cancellation import stop_request
    stop_request(event)
    # The worker can finish and a different request can acquire the lock while Stop wakes it.
    with query_handoff:
        if _chat_cancel_event is event:
            from .bridge import runtime as bridge_runtime
            bridge_runtime.cancel_active_request("stop")


def submit_text_query(
    text: str,
    *,
    on_start=None,
    on_token=None,
    on_tool_call=None,
    on_complete=None,
    on_busy=None,
    use_ipc: bool = False,
    origin: str = "chat",
    attachments: tuple = (),
    dialogue_memory=None,
    cancel_event: Optional[threading.Event] = None,
) -> None:
    """Submit a text query to the reply engine (fire-and-forget).

    Runs ``run_reply_engine`` on a worker thread with ``tts=None`` and the
    shared global dialogue memory, so text and voice are one conversation.
    Results are delivered via the per-call callbacks (bundled mode) and/or
    ``__CHAT__:`` IPC events (subprocess mode). See ``chat_window.spec.md``.

    A second submission while one is running is rejected with a ``busy``
    event rather than queued. A running query can be cancelled with
    ``cancel_active_chat_query``; the reply is then dropped (``complete(None)``)
    rather than displayed.

    ``origin`` is ``chat`` for the desktop chat window and ``phone`` for a
    paired phone, which never takes the window in front of the PC as what the
    request is about (``memory/desktop_referents.spec.md``).

    ``attachments`` (``reply.attachments.RequestAttachment``) are what the owner attached to this one
    message in the web chat: they reach the model with the request and are never recorded in the dialogue
    memory (``webchat/webchat.spec.md``, Attachments).

    A voice satellite (``origin="satellite"``, ``voice_link/voice_link.spec.md``) is a conversation of its
    own: it passes its ``dialogue_memory``, which never reaches the shared one or the diary, and a
    ``cancel_event`` for ``cancel_text_query``.
    """
    if not text or not text.strip():
        return

    callbacks = {
        "on_start": on_start,
        "on_token": on_token,
        "on_tool_call": on_tool_call,
        "on_complete": on_complete,
        "on_busy": on_busy,
    }

    dm = _global_dialogue_memory if dialogue_memory is None else dialogue_memory
    cfg = _global_cfg
    db = _global_db
    if dm is None or cfg is None or db is None:
        # Daemon not initialised (e.g. tests that don't boot main()). Fail
        # open with a None complete so the UI doesn't hang.
        _notify_chat("complete", None, callbacks=callbacks, use_ipc=use_ipc)
        return

    if is_stop_requested():
        # Daemon is shutting down. Don't spawn a worker that may use db after
        # close (bundled) or write to a dead pipe (subprocess).
        _notify_chat("complete", None, callbacks=callbacks, use_ipc=use_ipc)
        return

    # One query at a time: voice and text share the lock.
    if not _chat_query_lock.acquire(blocking=False):
        _notify_chat("busy", None, callbacks=callbacks, use_ipc=use_ipc)
        debug_log("chat query rejected: another query is running", "chat")
        return

    _start_text_query_worker(text, dm, cfg, db, callbacks=callbacks, use_ipc=use_ipc, origin=origin,
                             attachments=tuple(attachments or ()), cancel_event=cancel_event)


def regenerate_chat_reply(
    text: str,
    *,
    occurrence: int = 0,
    on_rewind=None,
    on_start=None,
    on_token=None,
    on_tool_call=None,
    on_complete=None,
    on_busy=None,
    use_ipc: bool = False,
) -> None:
    """Rewind the conversation to before a typed message and ask it again (chat Rewind).

    The message is found in the shared dialogue memory by its redacted
    content (or as given, for a turn the window seeded already redacted),
    ``occurrence`` counting back from the latest user turn with that content
    (``DialogueMemory.rewind_before_user_text``). The turn and
    everything after it are dropped, then ``text`` is run again as a fresh
    query, all under one hold of the query lock so no other query can slip
    in between. A ``rewind`` event reports first whether the turn was found:
    ``True`` is followed by the usual ``start`` / ``complete`` events, and
    ``False`` (the turn is no longer in memory, or the daemon is not
    running) changes nothing. A query already running answers ``busy``.
    """
    callbacks = {
        "on_rewind": on_rewind,
        "on_start": on_start,
        "on_token": on_token,
        "on_tool_call": on_tool_call,
        "on_complete": on_complete,
        "on_busy": on_busy,
    }
    dm = _global_dialogue_memory
    cfg = _global_cfg
    db = _global_db
    if not text or not text.strip() or dm is None or cfg is None or db is None or is_stop_requested():
        _notify_chat("rewind", False, callbacks=callbacks, use_ipc=use_ipc)
        return
    if not _chat_query_lock.acquire(blocking=False):
        _notify_chat("busy", None, callbacks=callbacks, use_ipc=use_ipc)
        debug_log("chat rewind rejected: a query is in flight", "chat")
        return
    try:
        from .utils.redact import redact
        # Memory holds turns redacted. A typed message is matched by its
        # redaction; one the window seeded from the hot window is shown as
        # stored, already redacted, and redaction is not idempotent.
        rewound = (dm.rewind_before_user_text(redact(text), occurrence)
                   or dm.rewind_before_user_text(text, occurrence))
    except Exception as exc:
        debug_log(f"chat rewind failed: {exc}", "chat")
        rewound = False
    _notify_chat("rewind", rewound, callbacks=callbacks, use_ipc=use_ipc)
    if not rewound:
        debug_log("chat rewind: the message is no longer in memory", "chat")
        _chat_query_lock.release()
        return
    debug_log("chat rewind applied, regenerating the reply", "chat")
    _start_text_query_worker(text, dm, cfg, db, callbacks=callbacks, use_ipc=use_ipc, origin="chat")


def rewind_chat_conversation(
    history: list,
    keep: int,
    text: str,
    *,
    on_rewind=None,
    on_start=None,
    on_token=None,
    on_tool_call=None,
    on_complete=None,
    on_busy=None,
    origin: str = "chat",
) -> None:
    """Take the conversation back to just before a stored message of the web chat's open chat and ask ``text``
    (the message as it was, or edited) as a fresh query, under one hold of the query lock (``webchat.spec.md``,
    Edit, regenerate and Rewind).

    ``history`` is the open chat's stored turns, oldest first, as ``{"role", "content"}`` dicts (a private turn
    carries ``"diary": False`` and its ``private_sources``); the first ``keep`` of them stay and the rest are taken
    back. The memory mirrors the chat, so the point is found by position: the memory's turns must be the chat's
    newest turns (memory may hold them redacted once more, as a chat opened again does). When memory holds fewer
    turns than are taken back, it is replaced by the chat's turns before the point, counted as summarised. The
    turns taken back never get a diary pass of their own.

    ``on_rewind(cursor)`` reports first: the mirror cursor for ``DialogueMemory.messages_after`` once the rewind
    applied, or ``None`` when memory and chat disagree or the daemon is not running, which changes nothing. Given
    a cursor, it answers whether to go on: when it returns False or raises (the chat could not take its messages
    back), the conversation is put back as it was and nothing is asked; otherwise the usual ``start`` /
    ``complete`` follow. A query already running answers ``busy``."""
    callbacks = {"on_start": on_start, "on_token": on_token, "on_tool_call": on_tool_call,
                 "on_complete": on_complete, "on_busy": on_busy}
    dm, cfg, db = _global_dialogue_memory, _global_cfg, _global_db

    def report(cursor) -> bool:
        if on_rewind is None:
            return True
        try:
            return on_rewind(cursor) is not False
        except Exception as exc:
            debug_log(f"chat rewind callback failed: {type(exc).__name__}", "chat")
            return False

    if (not text or not text.strip() or dm is None or cfg is None or db is None or is_stop_requested()
            or not 0 <= keep <= len(history)):
        report(None)
        return
    if not _chat_query_lock.acquire(blocking=False):
        _notify_chat("busy", None, callbacks=callbacks, use_ipc=False)
        debug_log("chat rewind rejected: a query is in flight", "chat")
        return
    try:
        taken = _rewind_memory(dm, history, keep)
    except Exception as exc:
        debug_log(f"chat rewind failed: {type(exc).__name__}", "chat")
        taken = None
    if taken is None:
        report(None)
        debug_log("chat rewind refused: the conversation and the chat disagree", "chat")
        _chat_query_lock.release()
        return
    if not report(taken.cursor):
        try:
            dm.put_back(taken)
            debug_log("chat rewind undone: the chat could not take its messages back", "chat")
        finally:
            _chat_query_lock.release()
        return
    debug_log(f"chat rewind applied ({len(history) - keep} turns taken back), asking again", "chat")
    _start_text_query_worker(text, dm, cfg, db, callbacks=callbacks, use_ipc=False, origin=origin)


def _rewind_memory(dm, history: list, keep: int):
    """Take ``dm`` back to before ``history[keep]`` (``DialogueMemory.take_back``); the caller holds the query lock.
    A turn memory holds may be the chat's redacted once more. When memory holds nothing from before the point it
    gets the chat's turns before it, as opening the chat does. None when memory's turns are not the chat's newest
    ones."""
    from .utils.redact import redact
    from .webchat.hub import RESTORE_TURNS

    # Only the chat's newest turns can line up with memory's, so only as many as it holds are redacted. Meanwhile
    # memory can only lose its oldest turns (a diary pass) or gain a newest one (an announcement, which then does
    # not line up anyway).
    newest = len(history) - len(dm.all_messages())
    chat_turns = []
    for index, stored in enumerate(history):
        content = str(stored.get("content", "")).strip()
        chat_turns.append((stored.get("role"), (content, redact(content).strip()) if index >= newest else (content,)))
    restored = []
    for m in history[max(0, keep - RESTORE_TURNS):keep]:
        turn = {"role": m["role"], "content": redact(str(m["content"]))}
        if m.get("diary") is False:
            turn["diary"] = False
            turn["private_sources"] = [str(s) for s in (m.get("private_sources") or ())]
        restored.append(turn)
    return dm.take_back(chat_turns, keep, restored)


def _start_text_query_worker(text: str, dm, cfg, db, *, callbacks: dict, use_ipc: bool, origin: str,
                             attachments: tuple = (), cancel_event: Optional[threading.Event] = None) -> None:
    """Run one text query on a worker thread. The caller holds ``_chat_query_lock``; the worker releases it
    before ``complete`` is delivered, so a caller can send its next query from that callback."""
    # Per-query cancellation flag. The Stop button sets this; the reply engine ends the request at its
    # next step and drops the model call in flight, and the worker drops any reply that still arrives.
    global _chat_cancel_event
    cancel_event = cancel_event or threading.Event()
    _chat_cancel_event = cancel_event
    print(f"{TURN_LINE_PREFIX}{origin}", flush=True)

    def _worker() -> None:
        reply = None
        try:
            # Snapshot the redacted query for the start event. ``run_reply_engine``
            # redacts internally too; we mirror that here so the IPC stream and
            # the UI never carry raw user text even if the engine hasn't run yet.
            # Done inside the worker's try/except so a redaction failure fails
            # open (complete(None)) and the shared lock is released in finally
            # rather than leaking and blocking every future submission.
            from .utils.redact import redact
            display_query = redact(text)
            _notify_chat("start", display_query, callbacks=callbacks, use_ipc=use_ipc)
            from .reply.cancellation import cancel_scope
            from .reply.engine import run_reply_engine
            try:
                with cancel_scope(cancel_event):
                    reply = run_reply_engine(
                        db=db,
                        cfg=cfg,
                        tts=None,
                        text=text,
                        dialogue_memory=dm,
                        language=None,
                        quiet=True,
                        origin=origin,
                        **({"attachments": attachments} if attachments else {}),
                    )
            except RequestCancelled:
                reply = None
            if cancel_event.is_set():
                debug_log("chat query cancelled, dropping reply", "chat")
                reply = None
        except Exception as exc:
            # An exception's text can quote the request.
            debug_log(f"chat query worker error: {type(exc).__name__}", "chat")
            reply = None
        finally:
            global _chat_cancel_event
            with query_handoff:
                if _chat_cancel_event is cancel_event:
                    _chat_cancel_event = None
                _chat_query_lock.release()
        try:
            _notify_chat("complete", reply, callbacks=callbacks, use_ipc=use_ipc)
        except Exception as exc:
            debug_log(f"chat query complete callback failed: {type(exc).__name__}", "chat")

    try:
        threading.Thread(target=_worker, name="jarvis-chat-query", daemon=True).start()
    except Exception:
        # If thread spawning fails, release the lock so future queries work.
        _chat_cancel_event = None
        _chat_query_lock.release()
        _notify_chat("complete", None, callbacks=callbacks, use_ipc=use_ipc)


def handle_chat_query_stdin_line(line: str) -> bool:
    """Parse a stdin line as a chat-query submission (subprocess mode).

    Returns True if the line was a ``__CHAT_QUERY__:`` line and was handled
    (whether or not the query was accepted). Returns False for any other
    line, so the caller can still apply SHUTDOWN / EOF semantics.
    """
    line = line.strip()
    if not line.startswith(CHAT_QUERY_IPC_PREFIX):
        return False
    import json
    try:
        payload = json.loads(line[len(CHAT_QUERY_IPC_PREFIX):])
        text = payload.get("text", "")
    except Exception:
        debug_log("malformed __CHAT_QUERY__ line ignored", "chat_ipc")
        return True
    # Reject non-string payloads (e.g. {"text":[1]}) so a hostile or buggy
    # writer can't crash the stdin monitor via submit_text_query's str API.
    if not isinstance(text, str):
        debug_log("__CHAT_QUERY__ text payload is not a string, ignored", "chat_ipc")
        return True
    # In subprocess mode the reply comes back via __CHAT__: events on stdout.
    submit_text_query(text, use_ipc=True)
    return True


def handle_chat_cancel_stdin_line(line: str) -> bool:
    """Parse a stdin line as a chat-query cancellation (subprocess mode).

    Returns True when the line was a cancel instruction and was handled,
    False for anything else so the caller can apply its own semantics.
    Cancelling with nothing in flight is a no-op, not an error: the user
    can press Stop after the engine has already returned.
    """
    if line.strip() != CHAT_CANCEL_IPC_PREFIX:
        return False
    cancel_active_chat_query()
    return True


def toggle_manual_wake() -> None:
    """Orb click: stop whatever Jarvis is doing, or wake him as if the wake word were spoken alone.

    A typed request in flight is cancelled instead of waking. A no-op while no listener is running.
    """
    with query_handoff:
        if _chat_cancel_event is not None:
            debug_log("manual wake: stopping the typed request in progress", "jarvis")
            cancel_active_chat_query()
            return
    listener = _global_voice_listener
    if listener is None:
        debug_log("manual wake ignored: no voice listener running", "jarvis")
        return
    listener.toggle_manual_wake()


def listen_now() -> None:
    """A raised hand in gesture control: wait for a request, as a bare wake word does, without ending a wait
    already running or interrupting a reply. Ignored while a typed request is in flight or no listener runs."""
    if _chat_cancel_event is not None:
        debug_log("listen request ignored: a typed request is in flight", "jarvis")
        return
    listener = _global_voice_listener
    if listener is None:
        debug_log("listen request ignored: no voice listener running", "jarvis")
        return
    listener.listen_now()


def set_reply_mode(mode: str):
    """Switch the reply mode at runtime (tray, bundled mode). Returns the ``SwitchResult``.

    Only modes allowed in Settings are accepted. A request in flight is cancelled by the switch.
    """
    from .bridge import modes
    return modes.switch(mode)


def apply_saved_settings(keys) -> None:
    """Adopt the latest live settings in either daemon, without writing stale values back."""
    from .config import LIVE_ASSISTANT_KEYS, load_settings
    from .bridge import modes
    from . import personality

    changed = frozenset(keys) & LIVE_ASSISTANT_KEYS
    if not changed:
        return

    def read():
        cfg = _global_cfg
        if cfg is None:
            return None
        saved = load_settings()
        updates = {key: getattr(saved, key) for key in changed}
        if changed.intersection(("ollama_chat_model", "llm_chat_model")):
            # Never use a new server's model on a server awaiting restart.
            if cfg.llm_provider != saved.llm_provider:
                updates.pop("ollama_chat_model", None)
                updates.pop("llm_chat_model", None)
            elif cfg.llm_provider == "ollama":
                updates.update(ollama_chat_model=saved.ollama_chat_model, llm_chat_model=saved.llm_chat_model)
        if "reply_mode" in changed:
            for mode in modes.CLOUD_MODES:
                updates[mode + "_enabled"] = getattr(saved, mode + "_enabled")
        updated = dataclasses.replace(cfg, **updates)
        _adopt_settings(updated)
        if changed.intersection(("personality", "personality_custom_text")):
            personality.start(updated)
        if cfg.llm_provider == "ollama" and cfg.llm_chat_model != updated.llm_chat_model:
            from .llm import get_llm_backend
            threading.Thread(target=_swap_resident_models,
                             args=(get_llm_backend(cfg), cfg, updated, cfg.llm_chat_model),
                             daemon=True, name="local-model-swap").start()
        return updated

    debug_log(f"applying {len(changed)} live settings", "desktop")
    modes.refresh_settings(read, changed)


def handle_reply_mode_stdin_line(line: str) -> bool:
    """Parse a stdin line as a reply-mode switch request (subprocess mode).

    Returns True when the line was a reply-mode request, False for anything else.
    """
    if not line.startswith(REPLY_MODE_IPC_PREFIX):
        return False
    import json
    try:
        payload = json.loads(line[len(REPLY_MODE_IPC_PREFIX):])
        if isinstance(payload, dict) and isinstance(payload.get("reload"), list):
            keys = [name for name in payload["reload"] if isinstance(name, str)]
            threading.Thread(target=apply_saved_settings, args=(keys,), daemon=True, name="settings-reload").start()
            return True
        mode = payload.get("mode") if isinstance(payload, dict) else None
    except ValueError:
        mode = None
    if not isinstance(mode, str):
        debug_log("malformed reply mode request ignored", "jarvis")
        return True
    # The switch closes and starts child processes, so it never runs on the stdin reader.
    threading.Thread(target=set_reply_mode, args=(mode,), daemon=True, name="reply-mode-switch").start()
    return True


def set_activity_paused(paused: bool) -> bool:
    """Pause or resume the opt-in activity log (tray, bundled mode) and remember the choice."""
    from .memory import activity_runtime
    return activity_runtime.set_paused(paused)


def delete_activity_history() -> int:
    """Delete every recorded activity session (tray, bundled mode). Returns how many were removed."""
    from .memory import activity_runtime
    return activity_runtime.delete_history()


def rebuild_document_index() -> None:
    """Delete the document index and index again (tray, bundled mode)."""
    from .documents import runtime as documents_runtime
    documents_runtime.rebuild()


def delete_document_index() -> int:
    """Delete every stored document passage (tray, bundled mode). Returns how many were removed."""
    from .documents import runtime as documents_runtime
    return documents_runtime.delete_index()


def handle_documents_stdin_line(line: str) -> bool:
    """Parse a stdin line as a document search request (subprocess mode).

    Returns True when the line was a document search request (even a malformed one), False for anything else.
    """
    if not line.startswith(DOCUMENTS_IPC_PREFIX):
        return False
    import json
    try:
        payload = json.loads(line[len(DOCUMENTS_IPC_PREFIX):])
        action = payload.get("action") if isinstance(payload, dict) else None
    except ValueError:
        action = None
    handlers = {"rebuild": rebuild_document_index, "delete": delete_document_index}
    if action not in handlers:
        debug_log("malformed document search request ignored", "jarvis")
        return True
    # Deleting touches the database, so it never runs on the stdin reader.
    threading.Thread(target=handlers[action], daemon=True, name="documents-request").start()
    return True


def handle_activity_stdin_line(line: str) -> bool:
    """Parse a stdin line as an activity log request (subprocess mode).

    Returns True when the line was an activity request (even a malformed one), False for anything else.
    """
    if not line.startswith(ACTIVITY_IPC_PREFIX):
        return False
    import json
    try:
        payload = json.loads(line[len(ACTIVITY_IPC_PREFIX):])
        action = payload.get("action") if isinstance(payload, dict) else None
    except ValueError:
        action = None
    handlers = {"pause": lambda: set_activity_paused(True), "resume": lambda: set_activity_paused(False),
                "delete": delete_activity_history}
    if action not in handlers:
        debug_log("malformed activity request ignored", "jarvis")
        return True
    # Deleting touches the database, so it never runs on the stdin reader.
    threading.Thread(target=handlers[action], daemon=True, name="activity-request").start()
    return True


def _emit_reply_mode_state(mode: str, enabled: list) -> None:
    _emit_ipc_event(REPLY_MODE_EVENT_PREFIX, "state", {"mode": mode, "enabled": enabled}, "reply_mode")


def handle_wake_stdin_line(line: str) -> bool:
    """Parse a stdin line as a manual wake request (subprocess mode).

    Returns True when the line was a wake request, False for anything else.
    """
    if line.strip() != WAKE_IPC_PREFIX:
        return False
    toggle_manual_wake()
    return True


def handle_chat_new_session_stdin_line(line: str) -> bool:
    """Parse a stdin line as a chat new-session instruction (subprocess mode).

    Returns True when the line was the new-session instruction and was
    handled, False otherwise so the caller can apply its own semantics.
    """
    if line.strip() != CHAT_NEW_SESSION_IPC_PREFIX:
        return False
    new_chat_session()
    return True


def handle_chat_rewind_stdin_line(line: str) -> bool:
    """Parse a stdin line as a chat rewind instruction (subprocess mode).

    Payload is ``{"text": "<the message>", "occurrence": N}`` (``occurrence``
    optional, 0 by default; see ``regenerate_chat_reply``). The outcome comes
    back as ``__CHAT__:`` events. Returns True when the line was a rewind
    instruction and was handled (whether or not a rewind actually happened),
    False for anything else.
    """
    line = line.strip()
    if not line.startswith(CHAT_REWIND_IPC_PREFIX):
        return False
    import json
    try:
        payload = json.loads(line[len(CHAT_REWIND_IPC_PREFIX):])
        text = payload.get("text")
        occurrence = payload.get("occurrence", 0)
    except Exception:
        debug_log("malformed __CHAT_REWIND__ line ignored", "chat_ipc")
        return True
    if not isinstance(text, str) or not isinstance(occurrence, int) or isinstance(occurrence, bool) or occurrence < 0:
        debug_log("__CHAT_REWIND__ payload not usable, ignored", "chat_ipc")
        return True
    regenerate_chat_reply(text, occurrence=occurrence, use_ipc=True)
    return True


def handle_chat_restore_stdin_line(line: str) -> bool:
    """Parse a stdin line as a session-restore instruction (subprocess mode).

    Payload is ``{"messages": [{"role", "content"}, ...]}``. Returns True
    when the line was a restore instruction and was handled (even if the
    payload was malformed), False for anything else.
    """
    line = line.strip()
    if not line.startswith(CHAT_RESTORE_IPC_PREFIX):
        return False
    import json
    try:
        payload = json.loads(line[len(CHAT_RESTORE_IPC_PREFIX):])
        messages = payload.get("messages", [])
    except Exception:
        debug_log("malformed __CHAT_RESTORE__ line ignored", "chat_ipc")
        return True
    if not isinstance(messages, list):
        debug_log("__CHAT_RESTORE__ messages not a list, ignored", "chat_ipc")
        return True
    set_chat_messages(messages)
    return True


def handle_ipc_stdin_line(line: str) -> bool:
    """Route one stripped stdin line from the desktop app (subprocess mode) to its handler.

    Returns True when a handler took the line, False for a line that is no request (ignored).
    ``SHUTDOWN`` and EOF are the stdin monitor's own business.
    """
    handlers = (
        handle_confirm_answer_stdin_line,
        handle_chat_cancel_stdin_line,
        handle_wake_stdin_line,
        handle_reply_mode_stdin_line,
        handle_activity_stdin_line,
        handle_documents_stdin_line,
        handle_chat_new_session_stdin_line,
        handle_chat_rewind_stdin_line,
        handle_chat_restore_stdin_line,
        handle_chat_query_stdin_line,
    )
    return any(handler(line) for handler in handlers)


def wait_for_chat_worker(timeout_sec: float = 5.0) -> bool:
    """Wait for an in-flight chat worker to finish, bounded.

    Shutdown runs the final diary pass and closes the database. A worker
    that started just before the stop request is still inside
    ``run_reply_engine`` with that connection open, so closing it under
    them raises on a closed SQLite handle, and the diary pass races their
    writes to dialogue memory.

    Returns True when the worker finished (or none was running), False on
    timeout — in which case the caller proceeds anyway rather than
    hanging the quit, which is the lesser of the two failures.
    """
    acquired = _chat_query_lock.acquire(timeout=timeout_sec)
    if acquired:
        _chat_query_lock.release()
        return True
    debug_log(
        f"chat worker still running after {timeout_sec}s, shutting down anyway",
        "chat",
    )
    return False


def is_stop_requested() -> bool:
    """Check if a stop has been requested."""
    return _global_stop_requested


def get_tts_engine():
    """Get the global TTS engine for speaking state polling (used by face widget)."""
    return _global_tts_engine


def get_dictation_engine():
    """Get the global dictation engine (used by desktop app for history window)."""
    return _global_dictation_engine


def _stdin_ipc_enabled() -> bool:
    """Whether this daemon reads its stdin for IPC.

    On Windows (shutdown signal) and whenever the desktop app explicitly signals it owns our stdin
    (subprocess chat query-in on any platform). The desktop app sets ``JARVIS_STDIN_IPC=1`` when
    spawning us so that a bare ``python -m jarvis.main < /dev/null`` (or a systemd unit with
    StandardInput=null) does NOT start the monitor and immediately exit on EOF. Bundled mode uses a
    QThread, not a subprocess, so it's skipped.
    """
    if getattr(sys, 'frozen', False):
        return False
    return sys.platform == "win32" or os.environ.get("JARVIS_STDIN_IPC") == "1"


def _install_signal_handlers() -> None:
    """Ensure signals like Ctrl+Break trigger clean shutdown."""
    def _raise_keyboard_interrupt(_signum, _frame):
        raise KeyboardInterrupt()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _raise_keyboard_interrupt)
            except Exception:
                pass


def _check_and_update_diary(
    db: Database, cfg, verbose: bool = False, force: bool = False, timeout_sec: Optional[float] = None,
    use_callbacks: bool = False, use_ipc: bool = False, total_timeout_sec: Optional[float] = None
) -> None:
    """Check if diary should be updated and perform batch update if needed.

    Args:
        timeout_sec: Optional override for LLM timeout. If None, uses cfg.llm_chat_timeout_sec.
                    During shutdown, a shorter timeout is used to allow graceful quit.
        use_callbacks: If True, uses the global diary update callbacks for UI updates.
        use_ipc: If True, emits diary events to stdout for IPC with desktop app (subprocess mode).
        total_timeout_sec: Optional bound on the whole update (shutdown); turns not summarised
                    within it stay pending.
    """
    global _global_dialogue_memory, _diary_update_callbacks

    debug_log(f"diary update check: force={force}, verbose={verbose}", "memory")

    # Helper to safely call callbacks and/or emit IPC events
    def _notify(event_type: str, data):
        # Map event types to callback names
        callback_map = {"chunks": "on_chunks", "status": "on_status", "token": "on_token", "complete": "on_complete"}
        callback_name = callback_map.get(event_type)

        # Call callback if set (bundled mode)
        if use_callbacks and callback_name and _diary_update_callbacks.get(callback_name):
            try:
                _diary_update_callbacks[callback_name](data)
            except Exception:
                pass

        # Emit IPC event (subprocess mode)
        if use_ipc:
            _emit_diary_event(event_type, data)

    if _global_dialogue_memory is None:
        debug_log("diary update skipped: dialogue_memory is None", "memory")
        _notify("complete", False)
        return

    try:
        should_update = force or _global_dialogue_memory.should_update_diary()
        debug_log(f"diary update: should_update={should_update}, force={force}", "memory")

        if should_update:
            # Display-only: get a snapshot of pending chunks to notify the UI.
            # The atomic snapshot for the actual save is captured inside
            # update_diary_from_dialogue_memory via get_pending_chunks_with_snapshot().
            pending_chunks = _global_dialogue_memory.get_pending_chunks()
            debug_log(f"diary update: found {len(pending_chunks)} pending chunks", "memory")

            if not pending_chunks:
                debug_log("diary update skipped: no pending chunks", "memory")
                _notify("complete", False)
                return

            # Notify about chunks and status
            _notify("chunks", pending_chunks)
            _notify("status", "Writing diary entry...")

            if verbose:
                try:
                    print("📝 Updating your diary. Please wait… (don't press Ctrl+C again)", file=sys.stderr, flush=True)
                except Exception:
                    pass

            source_app = "stdin" if cfg.use_stdin else "voice"
            effective_timeout = timeout_sec if timeout_sec is not None else cfg.llm_chat_timeout_sec

            # Create token handler that notifies via callback and/or IPC
            # For IPC mode, batch tokens to avoid overwhelming the receiver
            token_buffer = []
            last_flush_time = [time.time()]  # Use list for closure mutability
            TOKEN_FLUSH_INTERVAL = 0.1  # Flush every 100ms

            def on_token_handler(token: str):
                if use_callbacks:
                    # Callbacks can handle individual tokens (same process)
                    _notify("token", token)
                elif use_ipc:
                    # IPC mode: batch tokens to reduce event frequency
                    token_buffer.append(token)
                    now = time.time()
                    if now - last_flush_time[0] >= TOKEN_FLUSH_INTERVAL:
                        if token_buffer:
                            _emit_diary_event("token", "".join(token_buffer))
                            token_buffer.clear()
                        last_flush_time[0] = now

            # Only use token handler if we have callbacks or IPC enabled
            on_token = on_token_handler if (use_callbacks or use_ipc) else None

            # Graph best-child picker is a one-digit classification — a fast-tier
            # job, so placement runs on the small model instead of paging in the
            # big chat model for every fact.
            from .llm import resolve_model, Tier
            graph_picker_model = resolve_model(cfg, Tier.FAST)

            summary_id = update_diary_from_dialogue_memory(
                db=db,
                dialogue_memory=_global_dialogue_memory,
                cfg=cfg,
                source_app=source_app,
                voice_debug=cfg.voice_debug,
                timeout_sec=effective_timeout,
                force=force,
                on_token=on_token,
                thinking=getattr(cfg, 'llm_thinking_enabled', False),
                graph_picker_model=graph_picker_model,
                total_timeout_sec=total_timeout_sec,
            )

            # Flush any remaining tokens in IPC mode
            if use_ipc and token_buffer:
                _emit_diary_event("token", "".join(token_buffer))
                token_buffer.clear()

            if summary_id:
                debug_log(f"diary updated from dialogue memory: id={summary_id}", "memory")
                _notify("complete", True)
            else:
                debug_log("diary update from dialogue memory failed", "memory")
                _notify("complete", False)

            if verbose:
                try:
                    if summary_id:
                        print("✅ Diary update finished.", file=sys.stderr, flush=True)
                    else:
                        print("⚠️ Diary update failed. Shutting down anyway.", file=sys.stderr, flush=True)
                except Exception:
                    pass
        else:
            # No update needed
            _notify("complete", False)
    except Exception as e:
        debug_log(f"diary update check error: {e}", "memory")
        _notify("complete", False)


def _report_mcp_discovery(mcps: dict, tools: dict, errors: dict) -> None:
    """Print what each configured MCP server offers once background discovery is done."""
    counts: dict = {}
    for tool_name in tools:
        if "__" in tool_name:
            server_name = tool_name.split("__")[0]
            counts[server_name] = counts.get(server_name, 0) + 1
    print("📡 MCP tools discovered:", flush=True)
    for server_name in mcps:
        count = counts.get(server_name, 0)
        if count > 0:
            print(f"  ✅ {server_name}: {count} tools available", flush=True)
        elif server_name in errors:
            print(f"  ❌ {server_name}: {errors[server_name]}", flush=True)
        else:
            print(f"  ⚠️ {server_name}: no tools discovered", flush=True)
    if "_global" in errors:
        print(f"  ⚠️ MCP discovery failed: {errors['_global']}", flush=True)


def main(smoke_test: bool = False) -> None:
    """Main daemon entry point.

    Args:
        smoke_test: If True, initialise all components, print a success
            marker, and return without entering the main event loop.
            Used by CI smoke tests to verify the build is not broken.
    """
    global _global_dialogue_memory, _global_tts_engine, _global_dictation_engine
    global _warm_profile_graph_listener, _global_voice_listener

    # Reset stop flag at start (in case of restart)
    _clear_stop_request()

    _install_signal_handlers()
    close_state_channel = open_assistant_state_channel()

    cfg = load_settings()
    configure_windows_tools(cfg)
    configure_reply_mode_tool(cfg)
    configure_activity_log_tool(cfg)
    configure_document_search_tool(cfg)
    configure_screen_tool(cfg)
    configure_tv_tool(cfg)
    configure_home_tool(cfg)
    configure_apple_music_tool(cfg)
    configure_gesture_tool(cfg)
    configure_calendar_tool(cfg)
    configure_email_tool(cfg)
    # Local extensions (extensions/extensions.spec.md): after the built-in tools, before the voice engine.
    extensions = load_extensions(cfg)
    extensions.install()
    extensions.start()
    db = Database(cfg.db_path, cfg.sqlite_vss_path)
    # Expose cfg + db so the text-chat submission path shares the same store
    # and config as the voice listener (one conversation, one config).
    global _global_cfg, _global_db
    _global_cfg = cfg
    _global_db = db

    debug_log("daemon started", "jarvis")
    print("✓ Daemon started", flush=True)
    print(f"🧠 Using chat model: {cfg.llm_chat_model}", flush=True)
    print(f"🎤 Using whisper model: {cfg.whisper_model}", flush=True)

    # MCP preflight: servers start and list their tools in the background while the rest of
    # start-up (TTS, Whisper, model warm-ups) goes on; requests that need tools wait for it.
    mcps = getattr(cfg, "mcps", {}) or {}
    mcp_discovery: Optional[threading.Thread] = None
    if mcps:
        print(f"📡 Discovering MCP tools from {len(mcps)} server(s) in the background...", flush=True)
        mcp_discovery = start_mcp_discovery(
            mcps, on_done=lambda tools, errors: _report_mcp_discovery(mcps, tools, errors))
    else:
        print("📡 No MCP servers configured", flush=True)

    # Initialize dialogue memory with timeout
    print("💾 Initializing dialogue memory...", flush=True)
    _global_dialogue_memory = DialogueMemory(
        inactivity_timeout=cfg.dialogue_memory_timeout,
        max_interactions=20
    )
    print("✓ Dialogue memory initialized", flush=True)
    install_chat_result_delivery()

    # Reply mode: local starts nothing; an allowed cloud mode starts its background bridge.
    from .bridge import modes as reply_modes
    if _desktop_owns_stdio():
        # The desktop app owns our stdout: it shows the mode in the tray and on the orb.
        reply_modes.add_listener(_emit_reply_mode_state)
    reply_modes.start(cfg)
    # Personality: the character every reply route uses; voice and text can switch it at runtime.
    from . import personality
    print(f"🎭 Personality: {personality.LABELS[personality.start(cfg)]}", flush=True)

    # Opt-in activity log: starts nothing unless the user turned it on in Settings.
    from .memory import activity_runtime
    activity_runtime.start(cfg)
    # Opt-in document search: indexes nothing unless the user turned it on in Settings.
    from .documents import runtime as documents_runtime
    documents_runtime.start(cfg)

    # Wire the conversation-scoped warm-profile cache to graph mutations.
    # When the User or Directives branch is mutated mid-conversation, the
    # cached warm profile is dropped so the next reply rebuilds it from
    # the current graph state. World-branch writes (typical webSearch
    # extractions) do not touch warm profile, so they are ignored.
    try:
        from .memory.graph import (
            BRANCH_DIRECTIVES,
            BRANCH_USER,
            register_graph_mutation_listener,
        )

        _wp_relevant_branches = {BRANCH_USER, BRANCH_DIRECTIVES}

        # Read the DialogueMemory ref through the module global at fire
        # time, not via closure capture, so a future singleton swap (tests
        # or hot-reload) routes invalidation to the live instance instead
        # of the freed one.
        def _invalidate_wp_on_graph_mutation(*, action, node_id, branch):
            del action, node_id  # Only the branch matters for warm-profile filtering.
            if branch not in _wp_relevant_branches:
                return
            dm = _global_dialogue_memory
            if dm is None:
                return
            try:
                dm.invalidate_warm_profile()
                debug_log(
                    f"warm profile invalidated by {branch} graph mutation",
                    "memory",
                )
            except Exception as exc:
                debug_log(
                    f"warm profile invalidation failed (non-fatal): {exc}",
                    "memory",
                )

        # If a previous run left a listener registered (re-entry without
        # full process restart), drop it before installing the new one so
        # the registry never accumulates stale closures.
        if _warm_profile_graph_listener is not None:
            try:
                from .memory.graph import unregister_graph_mutation_listener
                unregister_graph_mutation_listener(_warm_profile_graph_listener)
            except Exception:
                pass
        register_graph_mutation_listener(_invalidate_wp_on_graph_mutation)
        _warm_profile_graph_listener = _invalidate_wp_on_graph_mutation
    except Exception as exc:
        debug_log(
            f"warm profile mutation listener wiring failed (non-fatal): {exc}",
            "memory",
        )

    # Knowledge graph: wipe + re-seed if the on-disk shape predates the
    # User/Directives/World taxonomy. Non-destructive to the diary —
    # users can re-import via the memory viewer.
    try:
        from .memory.graph import GraphMemoryStore
        _graph_store_boot = GraphMemoryStore(cfg.db_path)
        if _graph_store_boot.migrate_legacy_shape():
            print("🧹 Wiped legacy knowledge graph; re-seeded User / Directives / World branches", flush=True)
            print("   📥 Open the memory viewer and use 'Import from Diary' to repopulate.", flush=True)
        _graph_store_boot.close()
    except Exception as e:
        debug_log(f"graph legacy-shape migration failed (non-fatal): {e}", "memory")

    # Check location detection status
    if cfg.location_enabled and not is_location_available():
        print("⚠️ 📍 Optional location features unavailable. Add a GeoLite2 database in Setup → Location.", flush=True)
    elif cfg.location_enabled:
        location_context = get_location_context(
            config_ip=cfg.location_ip_address,
            auto_detect=cfg.location_auto_detect,
            resolve_cgnat_public_ip=cfg.location_cgnat_resolve_public_ip,
            location_cache_minutes=cfg.location_cache_minutes,
        )
        if location_context == "Location: Unknown":
            print("📍 Location detection not available", flush=True)
            if not is_location_available():
                print("     GeoLite2 database not found. Download from:", flush=True)
                print("     https://www.maxmind.com/en/geolite2/signup", flush=True)
            else:
                print("     Could not detect public IP address.", flush=True)
                print("     Configure 'location_ip_address' in config.json", flush=True)
                print("     or run the setup wizard to configure location.", flush=True)
        else:
            print(f"📍 {location_context}", flush=True)
    else:
        print("📍 Location services disabled", flush=True)

    # Initialize TTS
    print(f"🔊 Initializing TTS engine ({cfg.tts_engine})...", flush=True)
    tts = create_tts_engine(
        engine=cfg.tts_engine,
        enabled=cfg.tts_enabled,
        voice=cfg.tts_voice,
        rate=cfg.tts_rate,
        # Chatterbox parameters
        device=cfg.tts_chatterbox_device,
        audio_prompt_path=cfg.tts_chatterbox_audio_prompt,
        exaggeration=cfg.tts_chatterbox_exaggeration,
        cfg_weight=cfg.tts_chatterbox_cfg_weight,
        # Piper parameters
        piper_model_path=cfg.tts_piper_model_path,
        piper_speaker=cfg.tts_piper_speaker,
        piper_length_scale=cfg.tts_piper_length_scale,
        piper_noise_scale=cfg.tts_piper_noise_scale,
        piper_noise_w=cfg.tts_piper_noise_w,
        piper_sentence_silence=cfg.tts_piper_sentence_silence,
        piper_voice=cfg.tts_piper_voice,
        # Kokoro parameters
        kokoro_voice=cfg.tts_kokoro_voice,
        kokoro_speed=cfg.tts_kokoro_speed,
        kokoro_device=cfg.tts_kokoro_device,
        # Voice outputs: this PC and any an extension adds
        pc_speakers_enabled=cfg.tts_pc_speakers_enabled,
        voice_outputs=extensions.voice_outputs(),
    )
    _global_tts_engine = tts  # Expose for face widget speaking animation

    # Initialize voice listening (only if dependencies available). The voice loads here, on this
    # thread, while Whisper loads on the listener's, once the listener's microphone check is over.
    print("🎤 Preparing speech recognition in the background...", flush=True)
    voice_thread: Optional[threading.Thread] = None
    voice_thread = VoiceListener(db, cfg, tts, _global_dialogue_memory)
    _start_listener_then_tts(voice_thread, tts if tts.enabled else None,
                             check_window_sec=MICROPHONE_CHECK_WINDOW_SEC,
                             safety_cap_sec=MICROPHONE_CHECK_SAFETY_CAP_SEC)
    if tts.enabled:
        print("✓ TTS engine started", flush=True)
    else:
        print("  TTS disabled", flush=True)
    _global_voice_listener = voice_thread
    window_snap_service.set_talk_handler(listen_now)  # a raised hand in gesture control

    # Timers, alarms, reminders and scheduled routines (scheduler/scheduler.spec.md). Missed reminders
    # are announced once now; a scheduled routine holds the shared query lock while it runs.
    # The smoke test runs against the user's real database, so it never starts the scheduler: that would mark
    # reminders missed, fire them into a headless process and run scheduled routines a second time.
    from .scheduler import runtime as scheduler_runtime
    if smoke_test:
        print("⏰ Scheduler not started in the smoke test", flush=True)
    else:
        scheduler_runtime.start(cfg, deliver_announcement, db=db, exclusive=query_lock)

    # Initialize dictation engine (hold-to-dictate)
    dictation = None
    if bool(getattr(cfg, "dictation_enabled", True)):
        try:
            from .dictation.dictation_engine import DictationEngine as _DE  # noqa: F811

            def _on_dictation_start():
                voice_thread._dictation_active = True
                set_state(AssistantState.DICTATING)
                debug_log("dictation started — listener paused", "dictation")

            def _on_dictation_processing_start():
                set_state(AssistantState.DICTATION_PROCESSING)
                debug_log("dictation processing started — transcribing captured audio", "dictation")

            def _on_dictation_end():
                voice_thread._dictation_active = False
                set_state(AssistantState.IDLE)
                debug_log("dictation ended — listener resumed", "dictation")

            dictation = _DE(
                whisper_model_ref=lambda: voice_thread.model,
                whisper_backend_ref=lambda: voice_thread._whisper_backend,
                mlx_repo_ref=lambda: voice_thread._mlx_model_repo,
                hotkey=cfg.dictation_hotkey,
                sample_rate=int(getattr(cfg, "sample_rate", 16000)),
                on_dictation_start=_on_dictation_start,
                on_dictation_processing_start=_on_dictation_processing_start,
                on_dictation_end=_on_dictation_end,
                transcribe_lock=voice_thread.transcribe_lock,
                voice_device=getattr(cfg, "voice_device", None),
                filler_removal=getattr(cfg, "dictation_filler_removal", False),
                custom_dictionary=getattr(cfg, "dictation_custom_dictionary", []),
                cfg=cfg,
                thinking=getattr(cfg, "dictation_thinking_enabled", False),
            )
            dictation.start()
            _global_dictation_engine = dictation
            if dictation._started:
                from jarvis.dictation.dictation_engine import format_hotkey_display
                hotkey_display = format_hotkey_display(cfg.dictation_hotkey)
                print(f"🎙️ Dictation enabled (hold {hotkey_display} to dictate)", flush=True)
        except Exception as e:
            debug_log(f"dictation engine init failed: {e}", "dictation")
            print(f"  ⚠ Dictation not available: {e}", flush=True)
    else:
        print("🎙️ Dictation disabled", flush=True)

    if smoke_test:
        if mcp_discovery is not None:
            mcp_discovery.join(timeout=150.0)
        print("SMOKE_TEST_INIT_OK", flush=True)
        debug_log("smoke test: all components initialised successfully", "jarvis")

        # Clean shutdown: stop engines, close database, tear down MCP runtime.
        # The caller is responsible for printing SMOKE_TEST_PASSED / FAILED.
        scheduler_runtime.stop()
        if dictation is not None:
            try:
                dictation.stop()
            except Exception:
                pass

        _global_voice_listener = None
        window_snap_service.set_talk_handler(None)
        if voice_thread is not None:
            try:
                voice_thread.stop()
                voice_thread.join(timeout=2.0)
            except Exception:
                pass

        close_state_channel()
        _stop_engines_side_by_side(tts)
        activity_runtime.stop()
        documents_runtime.stop()
        smarthome_service.set_home(None)
        window_snap_service.stop_service()
        extensions.stop()
        db.close()

        if _warm_profile_graph_listener is not None:
            try:
                from .memory.graph import unregister_graph_mutation_listener
                unregister_graph_mutation_listener(_warm_profile_graph_listener)
            except Exception:
                pass
            _warm_profile_graph_listener = None

        # Reset module-level globals so in-process re-entry is clean.
        from .tools.confirmation import ORIGIN_CHAT, set_result_handler
        set_result_handler(None, origin=ORIGIN_CHAT)
        _global_dialogue_memory = None
        _global_tts_engine = None
        _global_dictation_engine = None

        return

    # Opt-in phone access: serves nothing unless the user turned it on in Settings.
    from .remote import runtime as remote_runtime
    remote_runtime.start(cfg)

    # Opt-in voice link for Home Assistant speakers: serves nothing unless the user turned it on in Settings.
    from .voice_link import runtime as voice_link_runtime
    voice_link_runtime.start(cfg)

    # Opt-in web chat: serves nothing unless the user turned it on in Settings.
    from .webchat import runtime as web_chat_runtime
    announce_web_chat(web_chat_runtime.start(cfg))

    from .memory import vector_backfill
    backfill = vector_backfill.start(cfg, is_query_running)

    # Periodic diary update checking
    last_diary_check = time.time()
    diary_check_interval = 60.0

    # Start stdin monitor thread.
    # Two jobs:
    #   1. Windows shutdown signal: CTRL_BREAK_EVENT doesn't work reliably with
    #      CREATE_NO_WINDOW, so we treat stdin EOF / a bare "SHUTDOWN" line as a
    #      stop request (unchanged behaviour).
    #   2. Subprocess chat query-in: the desktop app writes
    #      ``__CHAT_QUERY__:{"text":"..."}`` lines so the chat window can submit
    #      text when the daemon runs as a separate process. Non-chat lines are
    #      ignored so the monitor is a no-op for users who never open the chat.
    def stdin_monitor():
        try:
            # When parent closes our stdin, readline returns empty
            while True:
                line = sys.stdin.readline()
                if not line:  # EOF - stdin closed
                    debug_log("stdin closed, requesting stop", "jarvis")
                    request_stop()
                    break
                stripped = line.strip()
                if stripped == "SHUTDOWN":
                    debug_log("SHUTDOWN command received, requesting stop", "jarvis")
                    request_stop()
                    break
                # Any other line we don't recognise is silently ignored.
                handle_ipc_stdin_line(stripped)
        except Exception:
            pass  # stdin might not be available

    if _stdin_ipc_enabled():
        stdin_thread = threading.Thread(target=stdin_monitor, daemon=True)
        stdin_thread.start()
    # The answers come back through the stdin monitor, so dialogs are asked for only once it reads.
    install_desktop_confirmations()

    try:
        # Main daemon loop
        while not _global_stop_requested:
            if _wait_for_stop(1.0):
                break
            now = time.time()

            # Periodically check if diary should be updated
            if now - last_diary_check >= diary_check_interval:
                _check_and_update_diary(db, cfg, verbose=False)
                last_diary_check = now

        # Keep voice thread alive (unless stop requested)
        if voice_thread is not None:
            while voice_thread.is_alive() and not _global_stop_requested:
                if _wait_for_stop(0.5):
                    break
                _check_and_update_diary(db, cfg, verbose=False)

    except KeyboardInterrupt:
        debug_log("daemon received KeyboardInterrupt", "jarvis")
    finally:
        backfill.stop()
        print("🔄 Daemon shutting down - saving memory...", flush=True)
        debug_log("daemon finally block starting - performing cleanup", "jarvis")

        def _stop_dictation() -> None:
            if dictation is not None:
                debug_log("stopping dictation engine...", "jarvis")
                dictation.stop()
                debug_log("dictation engine stopped", "jarvis")

        def _stop_voice() -> None:
            global _global_voice_listener
            _global_voice_listener = None
            window_snap_service.set_talk_handler(None)
            if voice_thread is not None:
                debug_log("stopping voice thread...", "jarvis")
                voice_thread.stop()
                try:
                    voice_thread.join(timeout=2.0)
                except Exception:
                    pass
                debug_log("voice thread stopped", "jarvis")

        def _final_diary_update() -> None:
            debug_log("performing final diary update (force=True)...", "jarvis")
            print("📝 Updating diary before shutdown...", flush=True)
            # Check dialogue memory status
            if _global_dialogue_memory is None:
                print("⚠️ Dialogue memory is None - nothing to save", flush=True)
            else:
                # Display-only count; actual save uses the atomic snapshot path.
                pending = _global_dialogue_memory.get_pending_chunks()
                print(f"💬 Found {len(pending)} pending conversation chunks", flush=True)
            # Use callbacks if they were set by desktop app (for live UI updates in bundled mode)
            # Use IPC (stdout events) if callbacks not set (subprocess mode)
            use_callbacks = any(_diary_update_callbacks.values())
            use_ipc = not use_callbacks  # Subprocess mode - emit events to stdout
            _check_and_update_diary(db, cfg, verbose=True, force=True, timeout_sec=SHUTDOWN_DIARY_TIMEOUT_SEC,
                                    total_timeout_sec=SHUTDOWN_DIARY_TIMEOUT_SEC, use_callbacks=use_callbacks,
                                    use_ipc=use_ipc)
            print("✅ Diary update complete", flush=True)
            debug_log("diary update complete", "jarvis")

        _stop_in_order([
            # No new phone requests once shutdown has begun, and no new desktop dialogs.
            ("desktop-confirmations", uninstall_desktop_confirmations),
            ("phone-access", remote_runtime.stop),
            ("voice-link", voice_link_runtime.stop),
            ("scheduler", scheduler_runtime.stop),
            ("web-chat", web_chat_runtime.stop),
            # Let go of a held window and the camera first.
            ("gestures", window_snap_service.stop_service),
            # Clean shutdown - stop dictation first
            ("dictation", _stop_dictation),
            ("voice", _stop_voice),
            ("state-channel", close_state_channel),
            # A chat worker that started just before the stop request is still
            # inside run_reply_engine, holding the database connection the
            # diary pass below is about to use and the one db.close() will
            # shut. Wait for it, bounded: quitting a moment late beats a
            # closed-handle raise or a diary pass racing its writes.
            ("chat-worker", lambda: wait_for_chat_worker(timeout_sec=5.0)),
            ("diary", _final_diary_update),
            # TTS, the persistent MCP sessions (so subprocess-launched children such as
            # chrome-devtools-mcp's Chrome close cleanly) and the reply bridge stop side by side.
            ("engines", lambda: _stop_engines_side_by_side(tts)),
            ("activity-log", activity_runtime.stop),
            ("documents", documents_runtime.stop),
            ("smart-home", lambda: smarthome_service.set_home(None)),
            ("extensions", extensions.stop),
            ("database", db.close),
        ])

        # Drop the warm-profile graph listener so the module registry does
        # not retain a closure pointing at this run's DialogueMemory after
        # shutdown — relevant for tests and any embedder that re-runs the
        # daemon in-process.
        if _warm_profile_graph_listener is not None:
            try:
                from .memory.graph import unregister_graph_mutation_listener
                unregister_graph_mutation_listener(_warm_profile_graph_listener)
            except Exception:
                pass
            _warm_profile_graph_listener = None

        debug_log("daemon stopped", "jarvis")
        print("👋 Daemon stopped", flush=True)


if __name__ == "__main__":
    import sys as _sys
    smoke_test = "--smoke-test" in set(_sys.argv[1:])
    main(smoke_test=smoke_test)
