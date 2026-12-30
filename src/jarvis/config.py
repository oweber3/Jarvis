import os
import re
import sys
import json
import math
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional
from dotenv import load_dotenv

from .accounts.clients import BUILT_IN_OAUTH_CLIENTS

API_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high")


# ============================================================================
# SUPPORTED CHAT MODELS - Single Source of Truth
# ============================================================================
# This is the authoritative list of officially supported chat models.
# Other modules should import from here rather than defining their own lists.

SUPPORTED_CHAT_MODELS: Dict[str, Dict[str, str]] = {
    "qwen3.5:9b": {
        "name": "Qwen 3.5 9B (Default)",
        "description": "Capable agentic model for planning, tool use and conversation; ~6.6GB download",
        "size": "~6.6GB",
        "vram": "10GB+",
    },
    "gemma4:e2b": {
        "name": "Gemma 4 E2B",
        "description": "Fast, multimodal, effective 2B — a little dumb, occasionally fumbles tool calls; ~7.2GB download",
        "size": "~7.2GB",
        "vram": "8GB+",
    },
    "gemma4:e4b": {
        "name": "Gemma 4 E4B",
        "description": "Smarter tool use and reasoning, multimodal, effective 4B — ~9.6GB download",
        "size": "~9.6GB",
        "vram": "16GB+",
    },
    "gemma4:12b": {
        "name": "Gemma 4 12B (Best PC control)",
        "description": "Most reliable local model at controlling the PC in Jarvis's benchmark, and quick; ~7.6GB download",
        "size": "~7.6GB",
        "vram": "12GB+",
    },
    "qwen3.8:27b": {
        "name": "Qwen 3.8 27B (High-end)",
        "description": "Best performance, ~18GB download",
        "size": "~18GB",
        "vram": "24GB+",
    },
    "qwen3.5:0.8b": {
        "name": "Qwen 3.5 0.8B (Low-VRAM)",
        "description": "Tiny agentic model, strong reasoning for its size, built for tool-use flows; ~1.0GB download",
        "size": "~1.0GB",
        "vram": "2GB+",
    },
    "qwen3.5:4b": {
        "name": "Qwen 3.5 4B (Balanced)",
        "description": "Middle ground for quick tool-use commands: far more reliable than the 0.8B, much lighter than the 9B; ~3.3GB download",
        "size": "~3.3GB",
        "vram": "4GB+",
    },
}

# Tested tool-use models (docs/TOOL_MODEL_BENCHMARK.md) offered beside the
# catalogue above for the chat, fast and tool roles. They are kept out of
# SUPPORTED_CHAT_MODELS because that catalogue is the VRAM-tiered set the
# setup wizard recommends from, and these are deliberate picks, not
# recommendations for a given amount of graphics memory.
TOOL_USE_CHAT_MODELS: Dict[str, Dict[str, str]] = {
    "gpt-oss:20b": {
        "name": "GPT-OSS 20B (best tool use, ~13GB)",
        "description": "Chose tools best in testing; ~13.8GB, so it suits running every role on its own",
        "size": "~13.8GB",
        "vram": "16GB+",
    },
    "granite4.2:8b": {
        "name": "Granite 4.2 8B (light tool use, ~5GB)",
        "description": "Light alternative for tool use; ~5.3GB",
        "size": "~5.3GB",
        "vram": "8GB+",
    },
}

# Every chat model the app offers (Settings lists, the start-up model check).
# Single source of truth: anything offered here is never flagged as untested.
OFFERED_CHAT_MODELS: Dict[str, Dict[str, str]] = {**SUPPORTED_CHAT_MODELS, **TOOL_USE_CHAT_MODELS}

# The default chat model (first in the supported list)
DEFAULT_CHAT_MODEL = "qwen3.5:9b"
# Ollama-path default for the fast tier (voice intent, tool routing, and the
# other real-time classification passes). On an OpenAI-compatible chat
# provider an unset fast model resolves to the active chat model instead —
# this pull-name only exists on Ollama.
DEFAULT_FAST_MODEL = "qwen3.5:0.8b"

# One-tap commands on the phone app (fast-path phrases, sent as typed requests).
REMOTE_QUICK_ACTIONS = (
    "Pause the music", "Play the music", "Next song", "Volume up", "Volume down", "What's using the most RAM?",
)
# Folders document search indexes until the user lists others (known folder names, as localFiles reads them).
DOCUMENT_SEARCH_FOLDERS = ("Documents",)


def get_supported_model_ids() -> set[str]:
    """Get the IDs of every chat model the app offers, for quick lookup."""
    return set(OFFERED_CHAT_MODELS.keys())


def _default_dictation_hotkey() -> str:
    """Return the platform-appropriate default dictation hotkey.

    Aligned with WisprFlow defaults:
    - Windows: Ctrl+Win (pynput maps Win to ``cmd``)
    - macOS: Fn is not detectable by pynput, so use Ctrl+Option (WisprFlow
      fallback when Fn is unavailable)
    - Linux: Ctrl+Alt (mirrors macOS fallback)
    """
    if sys.platform == "win32":
        return "ctrl+cmd"
    elif sys.platform == "darwin":
        return "ctrl+alt"
    else:
        return "ctrl+alt"


def _default_db_path() -> str:
    base = Path.home() / ".local" / "share" / "jarvis"
    base.mkdir(parents=True, exist_ok=True)
    return str(base / "jarvis.db")


# The daemon adopts these without rebuilding the listener or changing model servers.
# The IPC carries only names. The daemon loads and validates the values itself.
LIVE_ASSISTANT_KEYS = frozenset({
    "reply_mode", "personality", "personality_custom_text", "speak_replies_early",
    "early_cloud_requests", "ollama_chat_model", "llm_chat_model",
    "codex_enabled", "codex_model", "codex_reasoning_effort", "codex_service_tier",
    "claude_enabled", "claude_model", "claude_effort",
    "api_enabled", "api_base_url", "api_display_name", "api_model", "api_reasoning_effort",
    "autopilot_brain", "autopilot_local_model", "autopilot_codex_model", "autopilot_codex_effort",
    "autopilot_codex_fast", "autopilot_claude_model", "autopilot_claude_effort", "autopilot_share_with_cloud",
    "autopilot_input_enabled", "autopilot_ask_first", "autopilot_resume_ms", "autopilot_diagnostics",
})


@dataclass(frozen=True)
class Settings:
    # Database & Storage
    db_path: str
    sqlite_vss_path: str | None

    # LLM & AI Models
    # Provider-aware fields (see src/jarvis/llm/llm.spec.md). The
    # `ollama_*` fields below are kept as aliases so any caller still
    # reading them keeps working when the provider is Ollama.
    llm_provider: str  # "ollama" | "openai_compatible"
    llm_base_url: str
    llm_api_key: str
    llm_chat_model: str
    embedding_provider: str  # "" (= same as llm_provider) | "ollama" | "openai_compatible"
    embedding_base_url: str
    embedding_api_key: str
    embedding_model: str
    # Disk-format aliases. Older config files name these fields, so they
    # stay readable here; the loader promotes their values into the
    # provider-aware fields above so everything inside the codebase reads
    # ``llm_*`` / ``embedding_*`` only.
    ollama_base_url: str
    ollama_embed_model: str
    ollama_chat_model: str
    llm_chat_timeout_sec: float
    llm_num_ctx: int
    # Ollama model residency between requests when low-power mode is off: a duration
    # with a unit ("30m", "2h") or whole seconds (-1 keeps models loaded).
    llm_keep_alive: str | int
    llm_routing_timeout_sec: float
    llm_tools_timeout_sec: float
    # Tight deadline for the cheap distil passes used by memory_digest and
    # tool_result_digest. Separate from `llm_tools_timeout_sec` because
    # those paths run a small classification-shaped LLM call, not a
    # long-running tool — a 5-minute ceiling there would stall replies.
    llm_digest_timeout_sec: float
    llm_embedding_timeout_sec: float

    # Profiles & Behavior
    use_stdin: bool
    voice_debug: bool

    # Text-to-Speech
    tts_enabled: bool
    tts_engine: str  # "piper" (default), "kokoro" or "chatterbox"
    tts_voice: str | None
    tts_rate: int | None  # Words per minute (WPM), 200=normal
    tts_chatterbox_device: str  # "cuda", "auto", or "cpu" for Chatterbox
    tts_chatterbox_audio_prompt: str | None  # Path to audio file for voice cloning with Chatterbox
    tts_chatterbox_exaggeration: float  # Emotion exaggeration control (0.0-1.0+)
    tts_chatterbox_cfg_weight: float  # CFG weight for quality/speed trade-off

    # Piper TTS
    tts_piper_model_path: str | None  # Path to .onnx voice model
    tts_piper_speaker: int | None  # Speaker ID for multi-speaker models
    tts_piper_length_scale: float  # Speed: <1.0 faster, >1.0 slower
    tts_piper_noise_scale: float  # Audio variation
    tts_piper_noise_w: float  # Phoneme width variation
    tts_piper_sentence_silence: float  # Post-sentence silence in seconds
    tts_piper_voice: str  # Catalogued voice id; tts_piper_model_path (a custom file) wins when set

    # Kokoro TTS (optional engine; its files download only when it is chosen)
    tts_kokoro_voice: str  # Kokoro voice id, e.g. "bm_george"
    tts_kokoro_speed: float  # 0.5-2.0, 1.0 = natural
    tts_kokoro_device: str  # "gpu" (graphics card when available, else processor) or "cpu"

    # Voice Input & Audio
    voice_device: str | None
    sample_rate: int
    voice_min_energy: float

    # Voice Collection & Timing
    voice_collect_seconds: float  # Silence after speech before a collected query is sent
    voice_max_collect_seconds: float
    voice_wake_wait_seconds: float  # Silence allowed after a bare wake word before the request

    # Wake Word Detection
    wake_word: str
    wake_aliases: list[str]
    wake_fuzzy_ratio: float
    wake_sound_enabled: bool  # the sound of the wake word gives early feedback (transcript still confirms)
    wake_sound_model: str  # built-in model name or path to an openWakeWord .onnx file
    wake_sound_threshold: float

    # Whisper Speech Recognition
    whisper_model: str
    whisper_backend: str  # "auto", "mlx", or "faster-whisper"
    whisper_device: str  # "cuda", "auto", or "cpu" (only for faster-whisper)
    whisper_compute_type: str
    whisper_min_confidence: float
    whisper_no_speech_threshold: float
    whisper_min_audio_duration: float

    # Voice Activity Detection (VAD)
    vad_enabled: bool
    speech_detector: str
    vad_aggressiveness: int
    vad_frame_ms: int
    vad_pre_roll_ms: int
    endpoint_silence_ms: int
    max_utterance_ms: int
    tts_max_utterance_ms: int

    # UI/UX Features
    hot_window_enabled: bool
    hot_window_seconds: float
    low_power_mode: bool

    # Echo Detection
    echo_energy_threshold: float
    echo_tolerance: float

    # Speaker verification and barge-in (the owner's voiceprint stays local)
    speaker_verification: str
    speaker_reject_threshold: float
    speaker_accept_threshold: float
    barge_in_enabled: bool
    barge_in_verify_ms: int
    speaker_barge_in_threshold: float

    # Fast tier — the small, warm, low-latency model behind the real-time
    # classification passes (the Model tiers table in llm.spec.md is the
    # authoritative context list).
    # Always resolved at config load: an explicit user value wins; unset
    # resolves to the small Ollama default on the Ollama chat path and to
    # the active chat model on an OpenAI-compatible provider. Read via
    # ``jarvis.llm.resolve_model(cfg, Tier.FAST)``.
    fast_model: str
    # Opt-in tool model: when set, a local reply's tools are chosen and called by this model and the
    # reply is written by the chat model (reply.spec.md, Tool-Model Mode). Empty = off. Read via
    # ``jarvis.llm.resolve_model(cfg, Tier.TOOL)``.
    tool_model: str
    # Reasoning before answering, per context: the reply loop (and its tool phase), the intent judge and
    # dictation clean-up. Each is a Settings switch; all default to off.
    llm_thinking_enabled: bool
    intent_judge_thinking_enabled: bool
    dictation_thinking_enabled: bool
    intent_judge_timeout_sec: float

    # Transcript Buffer - ambient speech context for intent judge
    transcript_buffer_duration_sec: float

    # Memory & Dialogue
    # Drives both the short-term memory window and forced diary update interval
    dialogue_memory_timeout: float
    memory_enrichment_max_results: int
    memory_enrichment_source: str  # "all", "diary", or "graph"
    # Tool-call + tool-result messages from prior replies in the hot window
    # are re-injected into the next turn so follow-ups can reuse them instead
    # of re-fetching. These knobs cap how many prior tool turns survive and
    # how much of each tool payload is retained (the fence markers of
    # UNTRUSTED WEB EXTRACT blocks are preserved on truncation).
    tool_carryover_max_turns: int
    tool_carryover_per_entry_chars: int
    # Distil diary + graph into a short relevance-filtered note via a cheap
    # LLM pass before injecting into the reply system prompt. When None
    # (the default), it auto-enables for SMALL models (≤7B) and stays off
    # for larger models that can handle raw dumps. Set explicitly to force.
    memory_digest_enabled: Optional[bool]
    # Distil raw tool-result payloads (e.g. webSearch extracts) into a
    # short, attributed fact note via a cheap LLM pass before appending
    # them as tool-role messages. When None (the default), it auto-enables
    # for SMALL models (≤7B) and stays off for larger models that ground
    # on the raw payload reliably. Set explicitly to force on/off.
    tool_result_digest_enabled: Optional[bool]

    # Agentic Loop
    agentic_max_turns: int
    tool_selection_strategy: str  # "all", "keyword", "embedding", or "llm"
    # Upper bound on toolSearchTool invocations per reply turn. The cap
    # prevents a small model from churning through the escape hatch forever
    # when no tool really fits.
    tool_search_max_calls: int
    # Whether the pre-loop planner is enabled. True = planner always runs;
    # False = planner never runs (legacy behaviour, with the
    # compound_query fallback still active). Default True — the planner
    # fails open to an empty plan so the cost of a miss is one cheap LLM
    # round-trip, and the upside is multi-step queries actually complete.
    planner_enabled: bool
    # Timeout for the planner LLM call. Short because the planner is on
    # the critical path — a long timeout would dominate first-token
    # latency for every query. Planner fails open on timeout.
    planner_timeout_sec: float

    # Location Services
    location_enabled: bool
    location_cache_minutes: int
    location_ip_address: str | None
    location_auto_detect: bool
    location_cgnat_resolve_public_ip: bool

    # Web Search
    web_search_enabled: bool
    # Optional Brave Search API key. When set, Brave is used as the primary
    # fallback when DuckDuckGo is rate-limited or returns no usable content.
    # Empty string means "not configured" — the tool then falls through to
    # the always-on Wikipedia fallback. Free tier is 2,000 queries/month.
    brave_search_api_key: str
    # Zero-config Wikipedia fallback toggle. When True (default), the tool
    # queries Wikipedia's REST summary API as a last resort before giving up
    # with the honest "blocked" envelope. Privacy-light (public API, no key,
    # no account) and language-aware via the Whisper-detected utterance
    # language.
    wikipedia_fallback_enabled: bool

    # Dictation (hold-to-dictate)
    dictation_enabled: bool
    dictation_hotkey: str
    dictation_filler_removal: bool
    dictation_custom_dictionary: list

    # MCP Integration
    mcps: Dict[str, Any]

    # Native Windows tools (application control, volume, media, system information)
    windows_tools_enabled: bool = True
    windows_app_aliases: Dict[str, str] = field(default_factory=dict)
    # Saved names -> exact file or folder paths, for "open my user manual".
    windows_path_aliases: Dict[str, str] = field(default_factory=dict)
    # Display labels -> device identifiers, and per-display named zones ([x, y, w, h] of the work area).
    windows_monitor_aliases: Dict[str, str] = field(default_factory=dict)
    # Labels -> playback device names, for "switch audio to my headphones".
    windows_audio_aliases: Dict[str, str] = field(default_factory=dict)
    windows_window_zones: Dict[str, Dict[str, list]] = field(default_factory=dict)
    # Named workspaces: sets of browser windows and apps opened and placed in one request.
    windows_workspaces: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # Routines: named chains of tool calls (routines/routines.spec.md). The value as written; the live set
    # of usable routines is loaded from it by ``routines.store``.
    routines: Dict[str, Any] = field(default_factory=dict)
    # Offer zones from Microsoft PowerToys FancyZones (read-only local files) when placing windows.
    windows_fancyzones_enabled: bool = True
    # The TV's address on the home network (a private IP). Empty leaves the tvControl tool unregistered.
    roku_host: str = ""
    # Smart home control through the user's own Home Assistant and/or MQTT broker (smarthome/smarthome.spec.md).
    # Off by default. The Home Assistant token and MQTT password live in the credential store, never here.
    smarthome_enabled: bool = False
    smarthome_ha_url: str = ""
    smarthome_ha_verify_tls: bool = True
    smarthome_mqtt_host: str = ""
    smarthome_mqtt_port: int = 1883
    smarthome_mqtt_username: str = ""
    smarthome_mqtt_tls: bool = False
    smarthome_mqtt_discovery_prefix: str = "homeassistant"
    # MQTT device ids (mqtt:<unique_id>) Jarvis never lists, names or controls.
    smarthome_mqtt_hidden: list[str] = field(default_factory=list)
    # Device ids that always ask before any change.
    smarthome_confirm_devices: list[str] = field(default_factory=list)
    # Play songs, albums, artists and library playlists in the Apple Music app (Windows). Off by default:
    # catalogue searches send the search text to Apple's public iTunes Search API.
    apple_music_enabled: bool = False
    # Two-letter store country for catalogue searches; empty uses the Windows region.
    apple_music_country: str = ""
    # Play Jarvis's voice on this PC's output device. Independent of any extension's voice output.
    tts_pc_speakers_enabled: bool = True
    fast_commands_enabled: bool = True
    fast_commands_locales: list[str] = field(default_factory=lambda: ['en'])
    # Local extensions to load, by folder name (extensions/extensions.spec.md). Empty loads none.
    extensions_enabled: list[str] = field(default_factory=list)
    # Folder holding the extension folders; empty means extensions/ at the root of the checkout.
    extensions_dir: str = ""

    # Personality (see src/jarvis/personality.spec.md): the character replies use in every reply mode,
    # the user's own description for "custom", and optional voice settings paired with a personality.
    personality: str = "butler"
    personality_custom_text: str = ""
    personality_voices: dict = field(default_factory=dict)

    # Reply mode: who answers requests (see src/jarvis/bridge/bridge.spec.md). Cloud modes can be
    # switched to only when allowed here.
    reply_mode: str = "local"
    early_cloud_requests: bool = False
    speak_replies_early: bool = True
    codex_enabled: bool = False
    claude_enabled: bool = False
    # Optional background Codex reply mode (see src/jarvis/codex_bridge/codex_bridge.spec.md)
    codex_model: str = "gpt-6-luna"
    codex_reasoning_effort: str = "low"
    codex_service_tier: str = ""
    whisper_hints_enabled: bool = False
    whisper_hint_words: list[str] = field(default_factory=list)
    whisper_language: str = ""  # empty: detected per utterance
    codex_executable: str = "codex"
    codex_timeout_sec: float = 90.0
    codex_queue_limit: int = 1
    codex_share_recent_dialogue: bool = True
    codex_recent_dialogue_messages: int = 6
    codex_share_desktop_referents: bool = True
    codex_share_foreground_window: bool = True
    codex_share_selected_text: bool = False
    codex_share_long_term_memory: bool = False
    codex_share_calendar: bool = False
    codex_share_email: bool = False
    codex_share_document_search: bool = False
    codex_share_activity_log: bool = False
    codex_share_smarthome: bool = False
    codex_share_lists_reminders: bool = True
    codex_max_tool_calls: int = 8
    # Optional background Claude reply mode (see src/jarvis/claude_bridge/claude_bridge.spec.md)
    claude_model: str = "haiku"
    claude_effort: str = "low"
    claude_executable: str = "claude"
    claude_timeout_sec: float = 90.0
    claude_queue_limit: int = 1
    claude_share_recent_dialogue: bool = True
    claude_recent_dialogue_messages: int = 6
    claude_share_desktop_referents: bool = True
    claude_share_foreground_window: bool = True
    claude_share_selected_text: bool = False
    claude_share_long_term_memory: bool = False
    claude_share_calendar: bool = False
    claude_share_email: bool = False
    claude_share_document_search: bool = False
    claude_share_activity_log: bool = False
    claude_share_smarthome: bool = False
    claude_share_lists_reminders: bool = True
    claude_max_tool_calls: int = 8
    api_enabled: bool = False
    api_display_name: str = ""
    api_base_url: str = ""
    api_model: str = ""
    api_reasoning_effort: str = ""
    api_timeout_sec: float = 90.0
    api_queue_limit: int = 1
    api_share_recent_dialogue: bool = True
    api_recent_dialogue_messages: int = 6
    api_share_desktop_referents: bool = True
    api_share_foreground_window: bool = True
    api_share_selected_text: bool = False
    api_share_long_term_memory: bool = False
    api_share_calendar: bool = False
    api_share_email: bool = False
    api_share_document_search: bool = False
    api_share_activity_log: bool = False
    api_share_smarthome: bool = False
    api_share_lists_reminders: bool = True
    api_max_tool_calls: int = 8

    # Opt-in activity log (see src/jarvis/memory/activity_log.spec.md): foreground application and
    # redacted window title over time, kept in the local database. Off by default.
    activity_log_enabled: bool = False
    activity_log_paused: bool = False
    activity_log_retention_days: int = 30
    activity_log_idle_after_sec: float = 300.0
    activity_log_excluded_processes: list[str] = field(default_factory=lambda: _activity_defaults()[0])
    activity_log_private_title_markers: list[str] = field(default_factory=lambda: _activity_defaults()[1])

    # Opt-in document search (see src/jarvis/documents/documents.spec.md): a local semantic index of the
    # listed folders inside the home folder, kept in the local database. Off by default.
    document_search_enabled: bool = False
    document_search_folders: list[str] = field(default_factory=lambda: list(DOCUMENT_SEARCH_FOLDERS))
    document_search_max_file_mb: int = 20
    document_search_rescan_minutes: int = 60
    # Read-only calendar (see src/jarvis/agenda/agenda.spec.md): Microsoft and Google sign-ins, secret ICS
    # addresses and classic Outlook. Addresses and sign-ins live in the credential store, never here. Off by
    # default; added in Settings > Connections > Calendar and email (or python -m jarvis.agenda).
    calendar_enabled: bool = False
    calendar_sources: list[Dict[str, Any]] = field(default_factory=list)
    calendar_cache_minutes: int = 15
    # Read-only email (see src/jarvis/mail/mail.spec.md): IMAP, classic Outlook and Microsoft accounts.
    # Passwords and sign-ins live in the credential store. Off by default; added in Settings > Calendar &
    # Email (or python -m jarvis.mail).
    email_enabled: bool = False
    email_accounts: list[Dict[str, Any]] = field(default_factory=list)
    # The OAuth apps behind "Sign in with Microsoft" and "Sign in with Google" (accounts/accounts.spec.md).
    # Defaults are jarvis.accounts.clients.BUILT_IN_OAUTH_CLIENTS; empty turns that sign-in off.
    microsoft_oauth_client_id: str = ""
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""

    # Screen awareness (see src/jarvis/tools/builtin/screenshot.spec.md): the screenshot tool looks at the
    # screen only when a request asks about it. Off removes the tool from every reply mode.
    screen_awareness_enabled: bool = True

    # Autopilot (see src/jarvis/autopilot/autopilot.spec.md): a session the user starts, in which Jarvis points at
    # things on the screen (Guide) or does them (Control). Off means nothing can start one.
    autopilot_enabled: bool = False
    autopilot_hotkey: str = ""
    autopilot_excluded_apps: list = field(default_factory=list)
    autopilot_idle_minutes: int = 5
    autopilot_max_steps: int = 25
    autopilot_hotkey_level: str = "guide"
    autopilot_brain: str = "follow"
    autopilot_local_model: str = ""
    autopilot_codex_model: str = "gpt-6.1-terra"
    autopilot_codex_effort: str = "low"
    autopilot_codex_fast: bool = False
    autopilot_claude_model: str = "sonnet"
    autopilot_claude_effort: str = "low"
    autopilot_share_with_cloud: bool = False
    autopilot_input_enabled: bool = False
    autopilot_ask_first: bool = True
    autopilot_resume_ms: int = 1500
    autopilot_diagnostics: bool | str = "auto"
    # Gesture snapping (see src/jarvis/gestures/gestures.spec.md, Gesture snapping): offers gestureControl, which
    # turns the webcam on only when asked. Gestures are counted raised fingers; the finger thresholds are curl
    # ratios (wrist-to-tip over wrist-to-middle-joint distance): up above finger_up, down below finger_down.
    gesture_snap_enabled: bool = False
    gesture_snap_camera: int = 0
    gesture_snap_hand: str = "any"
    gesture_snap_comfort_box: float = 0.5
    gesture_snap_finger_up: float = 1.2
    gesture_snap_finger_down: float = 0.95
    gesture_snap_debounce_ms: int = 100
    gesture_snap_scroll_speed: float = 15.0
    gesture_snap_smoothing: float = 1.0
    gesture_snap_speed_response: float = 0.005
    gesture_snap_talk: bool = True
    gesture_snap_two_hands: bool = True
    gesture_snap_pointer_ring: bool = True

    # File deletion (see src/jarvis/tools/builtin/local_files.spec.md): off means no request can delete a
    # file, on any route. On, a delete still needs the user's confirmation.
    file_delete_enabled: bool = False

    # Opt-in phone access (see src/jarvis/remote/remote.spec.md): the phone app served by the daemon to
    # paired phones on private networks. Off by default.
    remote_access_enabled: bool = False
    remote_access_host: str = "0.0.0.0"
    remote_access_port: int = 8765
    remote_access_allow_confirm: bool = True
    remote_access_quick_actions: list[str] = field(default_factory=lambda: list(REMOTE_QUICK_ACTIONS))
    # HTTPS for phone access (the phone's microphone needs it): a certificate chain and key in PEM, and the
    # certificate's DNS name. Written by `python -m jarvis.remote cert`; empty serves plain HTTP.
    remote_access_tls_cert: str = ""
    remote_access_tls_key: str = ""
    remote_access_tls_host: str = ""

    # Voice link: Home Assistant uses Jarvis to hear, answer and speak (voice_link/voice_link.spec.md)
    voice_link_enabled: bool = False
    voice_link_host: str = "0.0.0.0"
    voice_link_port: int = 8771
    # "kokoro:<voice>" or "piper:<voice>"; blank follows the PC's own local voice.
    voice_link_voice: str = ""
    # Where the speaker stands, for its weather. Blank: Jarvis asks, and never assumes this PC's place.
    voice_link_location: str = ""

    # Desktop appearance and preferred port for the loopback chat.
    appearance: str = "dark"
    web_chat_port: int = 8766


def _activity_defaults():
    from .memory.activity_log import default_excluded_processes, default_private_title_markers
    return default_excluded_processes(), default_private_title_markers()


def default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "jarvis" / "config.json"
    return Path.home() / ".config" / "jarvis" / "config.json"


def _read_json_object(path: Path) -> Dict[str, Any]:
    """Only a missing file is a safe starting point for a new config."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def _load_json(path: Path) -> Dict[str, Any]:
    """Allow read-only callers to run with defaults even during file recovery."""
    try:
        return _read_json_object(path)
    except (OSError, ValueError, RecursionError):
        return {}


def _save_json(path: Path, data: Dict[str, Any]) -> bool:
    """Refuse a whole-file save if the existing settings cannot be read."""
    try:
        _read_json_object(path)
    except (OSError, ValueError, RecursionError):
        print("⚠️ Could not read config.json. The file has been left untouched.", flush=True)
        return False
    return _write_json(path, data)


def _write_json(path: Path, data: Dict[str, Any]) -> bool:
    """Save config data to JSON file. Returns True on success.

    Writes to a temp file in the same directory and ``os.replace()``s it
    over the target, so a crash mid-write leaves the existing config
    untouched instead of truncated.

    Restricts the saved file to ``0o600`` on POSIX: API keys live in the
    credential store (``jarvis.credentials``), but a key stays in the file
    when no store was available to take it. ``chmod`` is a no-op on Windows
    but is wrapped in a try so platform quirks never fail the save.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({k: v for k, v in data.items() if k not in {"api_key", "api.connection"}}, f, indent=2)
            try:
                tmp_path.chmod(0o600)
            except OSError:
                pass
            # A Windows reader (including the daemon reloading the last edit)
            # can briefly deny the rename. Retry only that same atomic swap.
            for attempt in range(4):
                try:
                    os.replace(tmp_path, path)
                    break
                except PermissionError as exc:
                    if attempt == 3 or getattr(exc, "winerror", None) not in (5, 32):
                        raise
                    time.sleep(0.005 * 2**attempt)
        except Exception:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise
        return True
    except Exception:
        return False


REPLY_MODES = ("local", "codex", "claude", "api")


def _reply_mode(value: Any) -> str:
    """Only an exact, recognised mode selects a bridge; anything else is local."""
    if isinstance(value, str) and value.strip().lower() in REPLY_MODES:
        return value.strip().lower()
    return "local"


# Go's time.ParseDuration grammar, which Ollama uses for keep_alive: "30m", "1h30m", "1.5h", "-1m".
_DURATION_RE = re.compile(r"-?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:ns|us|µs|μs|ms|s|m|h))+")


def _keep_alive(value: Any, default: str) -> str | int:
    """An Ollama ``keep_alive`` value: a duration with a unit, or whole seconds."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"-?\d+", text):
            return int(text)
        if _DURATION_RE.fullmatch(text):
            return text
    from .debug import debug_log
    debug_log("Ignored an invalid llm_keep_alive value; using the default.", "config")
    return default


def _within(value: Any, default: float, low: float, high: float, cast=float):
    """A number clamped to ``low``..``high``; anything that is not a number gives ``default``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return cast(min(max(float(value), low), high))


def _autopilot_model_settings(merged: Dict[str, Any], defaults: Dict[str, Any]) -> Dict[str, Any]:
    """Whose model Autopilot uses and what Control may do. Permissions count only when they are exactly true."""
    def choice(key: str, allowed) -> str:
        value = merged.get(key)
        value = value.strip().lower() if isinstance(value, str) else None
        return value if value in allowed else defaults[key]

    efforts = ("", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
    return {
        "autopilot_hotkey_level": choice("autopilot_hotkey_level", ("guide", "control")),
        "autopilot_brain": choice("autopilot_brain", ("follow", "local", "codex", "claude", "api")),
        "autopilot_local_model": _text(merged.get("autopilot_local_model"), ""),
        "autopilot_codex_model": _text(merged.get("autopilot_codex_model"), defaults["autopilot_codex_model"]),
        "autopilot_codex_effort": choice("autopilot_codex_effort", efforts),
        "autopilot_codex_fast": merged.get("autopilot_codex_fast") is True,
        "autopilot_claude_model": _text(merged.get("autopilot_claude_model"), defaults["autopilot_claude_model"]),
        "autopilot_claude_effort": choice("autopilot_claude_effort", efforts),
        "autopilot_share_with_cloud": merged.get("autopilot_share_with_cloud") is True,
        "autopilot_diagnostics": (merged["autopilot_diagnostics"]
                                  if type(merged.get("autopilot_diagnostics")) is bool else "auto"),
        "autopilot_input_enabled": merged.get("autopilot_input_enabled") is True,
        "autopilot_ask_first": merged.get("autopilot_ask_first") is not False,
        "autopilot_resume_ms": _within(merged.get("autopilot_resume_ms"), 1500, 300, 10000, int),
    }


def _gesture_snap_settings(merged: Dict[str, Any], defaults: Dict[str, Any]) -> Dict[str, Any]:
    """The gesture snapping keys, clamped to their ranges, with the finger down threshold always below up."""
    def get(key, low, high, cast=float):
        return _within(merged.get(key), defaults[key], low, high, cast)

    finger_up = get("gesture_snap_finger_up", 0.8, 2.0)
    finger_down = get("gesture_snap_finger_down", 0.5, 1.5)
    hand = merged.get("gesture_snap_hand")
    ring = merged.get("gesture_snap_pointer_ring")

    def flag(key: str) -> bool:
        value = merged.get(key)
        return value if isinstance(value, bool) else defaults[key]
    return {
        "gesture_snap_enabled": merged.get("gesture_snap_enabled") is True,
        "gesture_snap_camera": get("gesture_snap_camera", 0, 16, int),
        "gesture_snap_hand": hand if hand in ("any", "left", "right") else defaults["gesture_snap_hand"],
        "gesture_snap_comfort_box": get("gesture_snap_comfort_box", 0.15, 1.0),
        "gesture_snap_finger_up": finger_up,
        "gesture_snap_finger_down": finger_down if finger_down < finger_up else round(finger_up - 0.1, 3),
        "gesture_snap_debounce_ms": get("gesture_snap_debounce_ms", 0, 500, int),
        "gesture_snap_scroll_speed": get("gesture_snap_scroll_speed", 0.5, 60.0),
        "gesture_snap_smoothing": get("gesture_snap_smoothing", 0.05, 10.0),
        "gesture_snap_speed_response": get("gesture_snap_speed_response", 0.0, 0.1),
        "gesture_snap_pointer_ring": ring if isinstance(ring, bool) else defaults["gesture_snap_pointer_ring"],
        "gesture_snap_talk": flag("gesture_snap_talk"),
        "gesture_snap_two_hands": flag("gesture_snap_two_hands"),
    }


def _bounded_number(value: Any, default: float, minimum: float, cast=float):
    try:
        return max(minimum, cast(value))
    except (TypeError, ValueError):
        return default


# Calendar sources and email accounts: the keys each type may carry besides ``name`` and ``type``.
# Secrets (addresses, passwords, tokens) are never config keys; they live in the credential store.
# ``login`` names a stored sign-in (accounts/logins.py) and ``user`` is the signed-in address, for display.
_CALENDAR_SOURCE_FIELDS: Dict[str, tuple] = {"ics": (), "outlook": (), "microsoft": ("login", "user"),
                                             "google": ("login", "user")}
_EMAIL_ACCOUNT_FIELDS: Dict[str, tuple] = {"imap": ("host", "port", "username"), "outlook": (),
                                           "graph": ("login", "user")}


def _named_entries(value: Any, fields: Dict[str, tuple]) -> list:
    """Keep entries with a unique non-empty ``name`` and a known ``type``, and only that type's keys."""
    if not isinstance(value, list):
        return []
    kept: list = []
    seen: set = set()
    for entry in value:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name").strip() if isinstance(entry.get("name"), str) else ""
        kind = entry.get("type")
        if not name or "#" in name or kind not in fields or name.casefold() in seen:
            continue
        clean: Dict[str, Any] = {"name": name, "type": kind}
        for key in fields[kind]:
            item = entry.get(key)
            if key == "port":
                try:
                    port = int(item)
                except (TypeError, ValueError):
                    continue
                if 1 <= port <= 65535:
                    clean[key] = port
            elif isinstance(item, str) and item.strip():
                clean[key] = item.strip()
        seen.add(name.casefold())
        kept.append(clean)
    if len(kept) != len(value):
        from .debug import debug_log
        debug_log(f"Ignored {len(value) - len(kept)} invalid calendar or email entries.", "config")
    return kept


def _monitor_aliases(value: Any) -> Dict[str, str]:
    """Keep only non-empty text labels that name a display identifier."""
    if not isinstance(value, dict):
        return {}
    kept = {key: item for key, item in value.items()
            if isinstance(key, str) and isinstance(item, str) and key.strip() and item.strip()}
    if len(kept) != len(value):
        from .debug import debug_log
        debug_log(f"Ignored {len(value) - len(kept)} invalid display alias entries.", "config")
    return kept


def _store_country(value: Any) -> str:
    """A two-letter store country in upper case, or empty to use the Windows region."""
    text = value.strip() if isinstance(value, str) else ""
    return text.upper() if re.fullmatch(r"[A-Za-z]{2}", text) else ""


def _path_aliases(value: Any) -> Dict[str, str]:
    """Keep only non-empty text names that point at a file or folder path."""
    if not isinstance(value, dict):
        return {}
    kept = {key: item for key, item in value.items()
            if isinstance(key, str) and isinstance(item, str) and key.strip() and item.strip()}
    if len(kept) != len(value):
        from .debug import debug_log
        debug_log(f"Ignored {len(value) - len(kept)} invalid path alias entries.", "config")
    return kept


def _window_zones(value: Any) -> Dict[str, Dict[str, list]]:
    """Keep only well-formed zones. Invalid entries are unavailable; the file is untouched."""
    if not isinstance(value, dict):
        return {}
    from .platform.windows.displays import normalise_zone
    zones: Dict[str, Dict[str, list]] = {}
    dropped = 0
    for device, named in value.items():
        if not (isinstance(device, str) and device.strip() and isinstance(named, dict)):
            dropped += 1
            continue
        for label, zone in named.items():
            try:
                if not (isinstance(label, str) and label.strip()):
                    raise ValueError("zone label")
                zones.setdefault(device, {})[label] = list(normalise_zone(zone))
            except ValueError:
                dropped += 1
    if dropped:
        from .debug import debug_log
        debug_log(f"Ignored {dropped} invalid window zone entries.", "config")
    return zones


def _workspaces(value: Any) -> Dict[str, Dict[str, Any]]:
    """Keep only well-formed workspaces. Invalid entries are unavailable; the file is untouched."""
    from .platform.windows.workspaces import load_workspaces
    return load_workspaces(value)


def _text(value: Any, default: str) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else default


def _port(value: Any, default: int) -> int:
    """A TCP port from 1024 to 65535, or ``default``."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1024 <= value <= 65535:
        return default
    return value


def _string_list(value: Any, default: list) -> list:
    """The non-empty text entries of a list, or ``default`` when the value is not a list."""
    if not isinstance(value, list):
        return list(default)
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


# Switches that no longer do anything. They are dropped from config.json wherever they are found.
_RETIRED_KEYS = frozenset({"web_chat_enabled", "wake_overlay_enabled"})


def _migrate_config(cfg_path: Path, cfg_json: Dict[str, Any]) -> Dict[str, Any]:
    """
    Apply config migrations for version upgrades.

    Returns the (possibly modified) config dict.
    """
    modified = False

    # Get current migration version (0 if not set = pre-migration config)
    migration_version = cfg_json.get("_config_version", 0)
    for key in _RETIRED_KEYS & cfg_json.keys():
        cfg_json.pop(key)
        modified = True

    # Migration v1: tts_engine "system" -> "piper"
    # Piper is now the default TTS with auto-download support.
    if migration_version < 1:
        if cfg_json.get("tts_engine") == "system":
            cfg_json["tts_engine"] = "piper"
            print("📢 Upgraded TTS engine: system → piper (neural voice with auto-download)", flush=True)
            print("   To revert: set \"tts_engine\": \"system\" in config.json", flush=True)
        cfg_json["_config_version"] = 1
        modified = True

    # Migration v2: promote any ``ollama_*`` keys on disk into the
    # provider-aware ``llm_*`` / ``embedding_*`` shape. Default
    # ``llm_provider`` is ``"ollama"`` so existing installs keep their
    # behaviour. The old keys are left in place on disk so a downgrade
    # to an older Jarvis build still finds them.
    if migration_version < 2:
        if "llm_provider" not in cfg_json:
            cfg_json["llm_provider"] = "ollama"
        ollama_url = cfg_json.get("ollama_base_url")
        if ollama_url and not cfg_json.get("llm_base_url"):
            cfg_json["llm_base_url"] = ollama_url
        chat_model = cfg_json.get("ollama_chat_model")
        if chat_model and not cfg_json.get("llm_chat_model"):
            cfg_json["llm_chat_model"] = chat_model
        embed_model = cfg_json.get("ollama_embed_model")
        if embed_model and not cfg_json.get("embedding_model"):
            cfg_json["embedding_model"] = embed_model
        cfg_json["_config_version"] = 2
        modified = True

    # Migration v3: fold the per-context model keys into the two-tier
    # model system. An explicitly chosen judge (or, failing that, router)
    # model becomes ``fast_model``; the old default value does not promote,
    # so default upgrades keep reaching existing installs. The retired keys
    # are removed — every fast-tier context reads ``fast_model`` now.
    if migration_version < 3:
        if not str(cfg_json.get("fast_model", "") or "").strip():
            for old_key in ("intent_judge_model", "tool_router_model"):
                candidate = str(cfg_json.get(old_key, "") or "").strip()
                if candidate and candidate != DEFAULT_FAST_MODEL:
                    cfg_json["fast_model"] = candidate
                    print(f"🧠 Model tiers: kept your {old_key} as fast_model ({candidate})", flush=True)
                    break
        for dead_key in ("intent_judge_model", "tool_router_model",
                         "evaluator_model", "planner_model"):
            cfg_json.pop(dead_key, None)
        cfg_json["_config_version"] = 3
        modified = True

    # Routing and tool execution have independent budgets. Preserve explicit
    # routing behaviour from the on-disk tool budget, without materialising defaults.
    if migration_version < 4:
        if "llm_tools_timeout_sec" in cfg_json:
            cfg_json.setdefault("llm_routing_timeout_sec", cfg_json["llm_tools_timeout_sec"])
        cfg_json["_config_version"] = 4
        modified = True

    # Codex runs as a hidden background process instead of through a visible desktop chat. An
    # explicit opt-in and its bounds carry over to the ``codex_*`` keys; visible-chat keys go.
    if migration_version < 5:
        mode = cfg_json.get("reply_mode")
        if isinstance(mode, str) and mode.strip().lower() == "codex_desktop":
            cfg_json["reply_mode"] = "codex"
        for suffix in ("timeout_sec", "queue_limit", "share_recent_dialogue", "recent_dialogue_messages",
                       "share_long_term_memory", "max_tool_calls"):
            if f"codex_desktop_{suffix}" in cfg_json:
                cfg_json.setdefault(f"codex_{suffix}", cfg_json.pop(f"codex_desktop_{suffix}"))
        for dead_key in ("codex_desktop_thread_id", "codex_desktop_chat_title", "codex_desktop_model_label",
                         "codex_desktop_busy_labels", "codex_desktop_navigate_to_thread",
                         "codex_desktop_accept_timeout_sec"):
            cfg_json.pop(dead_key, None)
        cfg_json["_config_version"] = 5
        modified = True

    # Cloud reply modes are switched at runtime among the allowed ones. A user already in Codex mode
    # keeps Codex allowed; nobody else is opted into anything.
    if migration_version < 6:
        mode = cfg_json.get("reply_mode")
        if isinstance(mode, str) and mode.strip().lower() == "codex":
            cfg_json.setdefault("codex_enabled", True)
        cfg_json["_config_version"] = 6
        modified = True

    # A single legacy grant covered all recipients allowed at the time of upgrade.
    # Keep this recipient list fixed so a new bridge cannot inherit access.
    if migration_version < 7:
        for source in ("calendar", "email", "activity_log", "document_search", "smarthome"):
            if cfg_json.pop(f"{source}_share_with_cloud", False) is True:
                for mode in ("codex", "claude", "api"):
                    if cfg_json.get(f"{mode}_enabled") is True:
                        cfg_json.setdefault(f"{mode}_share_{source}", True)
        cfg_json["_config_version"] = 7
        modified = True

    # API keys belong in the credential store. Not tied to a version: a key that could not move
    # (no store available) is tried again on every load, and a key is never dropped unstored.
    if _move_secrets_to_store(cfg_json):
        modified = True

    # Save migrated config
    if modified:
        if _save_json(cfg_path, cfg_json):
            pass  # Silent success
        else:
            print("   ⚠️ Could not save config migration (using new settings in memory).", flush=True)

    return cfg_json


# Keys already reported as left in config.json: the move is retried on every load, the warning is not.
_unstored_warned: set = set()


def _move_secrets_to_store(cfg_json: Dict[str, Any]) -> bool:
    """Move plaintext API keys from ``cfg_json`` into the credential store. Returns whether it changed."""
    from .credentials import SECRET_KEYS, set_secret
    changed = False
    for key in SECRET_KEYS:
        if key not in cfg_json:
            continue
        value = str(cfg_json.get(key) or "").strip()
        if value and not set_secret(key, value):
            if key not in _unstored_warned:
                _unstored_warned.add(key)
                print(f"   ⚠️ No credential store is available, so {key} stays in config.json for now.", flush=True)
            continue
        cfg_json.pop(key)
        changed = True
        if value:
            print(f"🔐 Moved {key} from config.json to the credential store", flush=True)
    return changed


def _config_path() -> Path:
    cfg_path_env = os.environ.get("JARVIS_CONFIG_PATH")
    return Path(cfg_path_env).expanduser() if cfg_path_env else default_config_path()


ORB_COLOURS = ("blue", "grey", "violet", "emerald")


def configured_orb_colour() -> str:
    """Only a known colour name can reach the phone, even with hand-edited settings."""
    value = read_config_file().get("orb_colour")
    return value if value in ORB_COLOURS else ORB_COLOURS[0]


def read_config_file() -> Dict[str, Any]:
    """The values written in the config file itself, without defaults or migrations ({} when absent)."""
    return _load_json(_config_path())


def appearance_choice(value: Any) -> str:
    return value if value in ("dark", "light", "system") else "dark"


def _config_lock(path: Path):
    from filelock import FileLock  # brings in asyncio, which starting up does not need

    # The file being replaced cannot itself carry the lock. The daemon and desktop
    # can run in different processes, and each process also has background writers.
    path.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(str(path) + ".lock", timeout=2)


def read_migrated_config(path: Path) -> Dict[str, Any]:
    """Read and upgrade the same revision under the writer lock."""
    from .credentials import SECRET_KEYS
    data = _load_json(path)
    if not data or (data.get("_config_version", 0) >= 7 and not data.keys() & _RETIRED_KEYS
                    and not data.keys() & set(SECRET_KEYS)):
        return data
    try:
        with _config_lock(path):
            data = _load_json(path)
            return _migrate_config(path, data) if data else {}
    except OSError:
        return _load_json(path)


def update_config_values(updates: Dict[str, Any], path: Optional[Path] = None, *,
                         expected: Optional[Dict[str, Any]] = None,
                         defaults: Optional[Dict[str, Any]] = None) -> bool:
    """Merge a small edit atomically. A stale editor can guard the keys it saw with expected."""
    from .credentials import SECRET_KEYS
    from .debug import debug_log
    secret = [key for key in updates if key in SECRET_KEYS or key in {"api_key", "api.connection"}]
    if secret:
        raise ValueError(f"API keys are stored with jarvis.credentials, not in config.json: {secret}")
    path = path or _config_path()
    defaults = get_default_config() if defaults is None else defaults
    try:
        with _config_lock(path):
            data = _read_json_object(path)
            # The first edit may allow a provider. Resolve grants against the previous recipients first.
            if any(key.endswith("_share_with_cloud") for key in data) and data.get("_config_version", 0) < 7:
                data = _migrate_config(path, data)
            for key, seen in (expected or {}).items():
                if data.get(key, defaults.get(key)) != seen:
                    return False
            for key, value in updates.items():
                if key in defaults and value == defaults[key]:
                    data.pop(key, None)
                else:
                    data[key] = value
            # Distinguish a deliberate return to Dark from a first visit that can import the browser choice.
            if "appearance" in updates:
                if updates["appearance"] == "dark":
                    data["_appearance_chosen"] = True
                else:
                    data.pop("_appearance_chosen", None)
            saved = _save_json(path, data)
    except (OSError, ValueError, RecursionError):
        print("⚠️ Could not update config.json. Check that it is readable and valid.", flush=True)
        saved = False
    debug_log(f"config update ({len(updates)} fields): {'ok' if saved else 'failed'}", "config")
    return saved


def load_config() -> Dict[str, Any]:
    """
    Load and return the merged configuration dictionary.

    Returns defaults merged with any values from the config file.
    Unlike load_settings(), this returns the raw dict instead of a Settings object.
    """
    cfg_path_env = os.environ.get("JARVIS_CONFIG_PATH")
    cfg_path = Path(cfg_path_env).expanduser() if cfg_path_env else default_config_path()
    cfg_json = read_migrated_config(cfg_path)

    defaults = get_default_config()
    return {**defaults, **cfg_json}


def _ensure_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [str(value)]


def _expand_path(value: Any) -> Optional[str]:
    """Normalise a user-supplied path setting: tilde-expanded string or None.

    User-authored config files and our docs use paths like
    "~/.local/share/jarvis/jarvis.db"; without expansion, mkdir creates or
    fails on a literal '~' directory and the daemon dies at boot (#467).
    """
    if value in (None, "", "null"):
        return None
    try:
        return str(Path(str(value)).expanduser())
    except Exception:
        return str(value)


def _expand_model_reference(value: Any) -> Optional[str]:
    """Normalise a model setting that may name a model rather than a file.

    A Whisper model is given as a size ("medium"), a Hugging Face repo ID
    ("owner/model"), or a directory on disk. Only the last is a path, and
    path normalisation would rewrite the repo ID's separator to a backslash
    on Windows, leaving an identifier the loader cannot resolve. Expansion
    therefore applies to what is recognisably a path and nothing else.
    """
    if value in (None, "", "null"):
        return None
    raw = str(value)
    try:
        is_a_path = raw.startswith("~") or Path(raw).is_absolute() or Path(raw).exists()
    except Exception:
        is_a_path = False
    return _expand_path(raw) if is_a_path else raw


def _ensure_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    # Accept list of pairs like [{"name":..., ...}] and convert to dict by name if present
    try:
        if isinstance(value, list):
            out: Dict[str, Any] = {}
            for item in value:
                if isinstance(item, dict):
                    key = str(item.get("name")) if item.get("name") is not None else None
                    if key:
                        out[key] = {k: v for k, v in item.items() if k != "name"}
            if out:
                return out
    except Exception:
        pass
    return {}


def get_default_config() -> Dict[str, Any]:
    """Returns the default configuration values."""
    return {
        # True from a new install's first launch until first-time setup is finished or left.
        "first_setup_pending": False,
        "windows_tools_enabled": True,
        "windows_app_aliases": {},
        "windows_path_aliases": {},
        "windows_monitor_aliases": {},
        "windows_audio_aliases": {},
        "windows_window_zones": {},
        "windows_workspaces": {},
        "routines": {},
        "windows_fancyzones_enabled": True,
        "roku_host": "",
        "smarthome_enabled": False,
        "smarthome_ha_url": "",
        "smarthome_ha_verify_tls": True,
        "smarthome_mqtt_host": "",
        "smarthome_mqtt_port": 1883,
        "smarthome_mqtt_username": "",
        "smarthome_mqtt_tls": False,
        "smarthome_mqtt_discovery_prefix": "homeassistant",
        "smarthome_mqtt_hidden": [],
        "smarthome_confirm_devices": [],
        "apple_music_enabled": False,
        "apple_music_country": "",
        "tts_pc_speakers_enabled": True,
        "fast_commands_enabled": True,
        "fast_commands_locales": ["en"],
        "extensions_enabled": [],
        "extensions_dir": "",
        "personality": "butler",
        "personality_custom_text": "",
        "personality_voices": {},
        "reply_mode": "local",
        "early_cloud_requests": False,
        "speak_replies_early": True,
        "codex_enabled": False,
        "claude_enabled": False,
        "codex_model": "gpt-6-luna",
        "codex_reasoning_effort": "low",
        "codex_service_tier": "",
        "codex_executable": "codex",
        "codex_timeout_sec": 90.0,
        "codex_queue_limit": 1,
        "codex_share_recent_dialogue": True,
        "codex_recent_dialogue_messages": 6,
        "codex_share_desktop_referents": True,
        "codex_share_foreground_window": True,
        "codex_share_selected_text": False,
        "codex_share_long_term_memory": False,
        "codex_share_calendar": False,
        "codex_share_email": False,
        "codex_share_document_search": False,
        "codex_share_activity_log": False,
        "codex_share_smarthome": False,
        "codex_share_lists_reminders": True,
        "codex_max_tool_calls": 8,
        "claude_model": "haiku",
        "claude_effort": "low",
        "claude_executable": "claude",
        "claude_timeout_sec": 90.0,
        "claude_queue_limit": 1,
        "claude_share_recent_dialogue": True,
        "claude_recent_dialogue_messages": 6,
        "claude_share_desktop_referents": True,
        "claude_share_foreground_window": True,
        "claude_share_selected_text": False,
        "claude_share_long_term_memory": False,
        "claude_share_calendar": False,
        "claude_share_email": False,
        "claude_share_document_search": False,
        "claude_share_activity_log": False,
        "claude_share_smarthome": False,
        "claude_share_lists_reminders": True,
        "claude_max_tool_calls": 8,
        "api_enabled": False,
        "api_display_name": "",
        "api_base_url": "",
        "api_model": "",
        "api_reasoning_effort": "",
        "api_timeout_sec": 90.0,
        "api_queue_limit": 1,
        "api_share_recent_dialogue": True,
        "api_recent_dialogue_messages": 6,
        "api_share_desktop_referents": True,
        "api_share_foreground_window": True,
        "api_share_selected_text": False,
        "api_share_long_term_memory": False,
        "api_share_calendar": False,
        "api_share_email": False,
        "api_share_document_search": False,
        "api_share_activity_log": False,
        "api_share_smarthome": False,
        "api_share_lists_reminders": True,
        "api_max_tool_calls": 8,
        "activity_log_enabled": False,
        "activity_log_paused": False,
        "activity_log_retention_days": 30,
        "activity_log_idle_after_sec": 300.0,
        "activity_log_excluded_processes": _activity_defaults()[0],
        "activity_log_private_title_markers": _activity_defaults()[1],
        "document_search_enabled": False,
        "document_search_folders": list(DOCUMENT_SEARCH_FOLDERS),
        "document_search_max_file_mb": 20,
        "document_search_rescan_minutes": 60,
        "calendar_enabled": False,
        "calendar_sources": [],
        "calendar_cache_minutes": 15,
        "email_enabled": False,
        "email_accounts": [],
        **BUILT_IN_OAUTH_CLIENTS,
        "screen_awareness_enabled": True,
        "file_delete_enabled": False,
        "autopilot_enabled": False,
        # A key combination such as ctrl+alt+g that starts Autopilot or ends it; empty for none
        "autopilot_hotkey": "",
        # Applications Autopilot never looks at, by process name
        "autopilot_excluded_apps": [],
        "autopilot_idle_minutes": 5,
        "autopilot_max_steps": 25,
        "autopilot_hotkey_level": "guide",  # guide or control
        # Whose model looks and decides: follow (the reply mode), local, codex, claude or api
        "autopilot_brain": "follow",
        "autopilot_local_model": "",  # empty: the chat model
        "autopilot_codex_model": "gpt-6.1-terra",
        "autopilot_codex_effort": "low",
        "autopilot_codex_fast": False,  # answers sooner and uses more of the ChatGPT allowance
        "autopilot_claude_model": "sonnet",
        "autopilot_claude_effort": "low",
        # What is on the screen may be sent to a cloud model while a session is on
        "autopilot_share_with_cloud": False,
        # Control may use the real mouse and keyboard where a control offers no other way
        "autopilot_input_enabled": False,
        "autopilot_ask_first": True,  # before sending, buying, deleting and the like in Control
        "autopilot_diagnostics": "auto",
        "autopilot_resume_ms": 1500,  # Control goes on this long after the user's last input
        "gesture_snap_enabled": False,
        "gesture_snap_camera": 0,
        "gesture_snap_hand": "any",
        "gesture_snap_comfort_box": 0.5,
        "gesture_snap_finger_up": 1.2,
        "gesture_snap_finger_down": 0.95,
        "gesture_snap_debounce_ms": 100,
        "gesture_snap_scroll_speed": 15.0,
        "gesture_snap_smoothing": 1.0,
        "gesture_snap_speed_response": 0.005,
        # An open hand held up for a second starts listening
        "gesture_snap_talk": True,
        # Look for two hands: two open hands zoom, crossed wrists turn gesture snapping off
        "gesture_snap_two_hands": True,
        # Desktop app: a glowing ring round the pointer while gesture snapping is on (desktop_app.pointer_ring)
        "gesture_snap_pointer_ring": True,
        "remote_access_enabled": False,
        "remote_access_host": "0.0.0.0",
        "remote_access_port": 8765,
        "remote_access_allow_confirm": True,
        "remote_access_quick_actions": list(REMOTE_QUICK_ACTIONS),
        "remote_access_tls_cert": "",
        "remote_access_tls_key": "",
        "remote_access_tls_host": "",

        "voice_link_enabled": False,
        "voice_link_host": "0.0.0.0",
        "voice_link_port": 8771,
        "voice_link_voice": "",
        "voice_link_location": "",
        "appearance": "dark",
        "web_chat_port": 8766,
        # Database & Storage
        "db_path": _default_db_path(),
        "sqlite_vss_path": None,

        # LLM & AI Models
        # Provider-aware fields. Default provider is ``ollama`` so a fresh
        # install needs no extra configuration. The ``ollama_*`` fields are
        # disk-format aliases for older config files; the loader promotes
        # their values into ``llm_*`` / ``embedding_*`` so everything inside
        # the codebase reads the provider-aware keys only.
        "llm_provider": "ollama",
        "llm_base_url": "",  # falls back to ollama_base_url when empty
        "llm_api_key": "",
        "llm_chat_model": "",  # falls back to ollama_chat_model when empty
        "embedding_provider": "",  # "" = same as llm_provider
        "embedding_base_url": "",
        "embedding_api_key": "",
        "embedding_model": "",  # falls back to ollama_embed_model when empty
        "ollama_base_url": "http://127.0.0.1:11434",
        "ollama_embed_model": "nomic-embed-text",
        "ollama_chat_model": DEFAULT_CHAT_MODEL,
        "llm_chat_timeout_sec": 45.0,
        "llm_num_ctx": 8192,
        "llm_keep_alive": "30m",
        "llm_routing_timeout_sec": 8.0,
        "llm_tools_timeout_sec": 300.0,
        # Cheap distil passes should fail fast — a hung digest call would
        # block the reply loop per tool call, amplified by agentic turns.
        "llm_digest_timeout_sec": 8.0,
        "llm_embedding_timeout_sec": 60.0,

        # Profiles & Behavior
        "use_stdin": False,


        # Text-to-Speech
        "tts_enabled": True,
        "tts_engine": "piper",  # "piper" (default), "kokoro" or "chatterbox"
        "tts_voice": None,
        "tts_rate": 200,  # Words per minute (WPM), 200=normal
        "tts_chatterbox_device": "cuda",  # "cuda" (recommended), "auto", or "cpu"
        "tts_chatterbox_audio_prompt": None,  # Path to audio file for voice cloning
        "tts_chatterbox_exaggeration": 0.5,  # Emotion exaggeration (0.0-1.0+)
        "tts_chatterbox_cfg_weight": 0.5,  # CFG weight for quality/speed trade-off

        # Piper TTS
        "tts_piper_model_path": None,  # Path to .onnx voice model
        "tts_piper_speaker": None,  # Speaker ID for multi-speaker models
        "tts_piper_length_scale": 0.65,  # Speed: <1.0 faster, >1.0 slower (0.65 = ~30% faster)
        "tts_piper_noise_scale": 0.8,  # Audio variation (higher = more expressive)
        "tts_piper_noise_w": 1.0,  # Phoneme width variation (higher = more lively)
        "tts_piper_sentence_silence": 0.2,  # Post-sentence silence in seconds
        "tts_piper_voice": "en_GB-alan-medium",  # Catalogued Piper voice (output/piper_voices.json)

        # Kokoro TTS (optional; model files download only when this engine is chosen)
        "tts_kokoro_voice": "bm_george",  # One of output/kokoro.py's KOKORO_VOICES
        "tts_kokoro_speed": 1.0,  # 0.5-2.0, 1.0 = natural
        "tts_kokoro_device": "gpu",  # "gpu" (graphics card when available, else processor) or "cpu"

        # Voice Input & Audio
        "voice_device": None,
        "sample_rate": 16000,
        "voice_min_energy": 0.02,

        # Voice Collection & Timing
        "voice_collect_seconds": 1.0,
        "voice_max_collect_seconds": 180.0,
        "voice_wake_wait_seconds": 4.5,

        # Wake Word Detection
        "wake_word": "jarvis",
        "wake_aliases": ["joris", "charis", "chavis", "jaivis", "jervis", "jarvus", "jarviz", "javis", "jairus", "jarryst", "chyrus"],
        "wake_fuzzy_ratio": 0.78,

        # Whisper Speech Recognition
        "whisper_model": "medium",
        "whisper_backend": "auto",  # "auto" (MLX on Apple Silicon, else faster-whisper), "mlx", or "faster-whisper"
        "whisper_device": "auto",  # "cuda" (recommended if available), "auto", or "cpu" (only for faster-whisper)
        "whisper_compute_type": "int8",
        "whisper_min_confidence": 0.3,  # Filter low-confidence segments (hallucinations)
        "whisper_no_speech_threshold": 0.5,  # Hard cutoff: reject segments where no_speech_prob >= this
        "whisper_min_audio_duration": 0.15,
        "whisper_hints_enabled": False,  # Give Whisper the names it is likely to hear
        "whisper_hint_words": [],  # Extra names to expect, on top of the ones Jarvis knows
        "whisper_language": "",  # empty: detect the language of each utterance; otherwise a code such as "en"

        # Voice Activity Detection (VAD)
        "vad_enabled": True,
        "speech_detector": "auto",
        "vad_aggressiveness": 2,
        "vad_frame_ms": 20,
        "vad_pre_roll_ms": 240,
        "endpoint_silence_ms": 600,
        "max_utterance_ms": 12000,
        "tts_max_utterance_ms": 3000,  # Shorter timeout during TTS for quick stop detection

        # UI/UX Features
        "hot_window_enabled": True,
        "hot_window_seconds": 3.0,
        "low_power_mode": False,
        "echo_energy_threshold": 2.0,
        "echo_tolerance": 0.3,  # Time tolerance for echo detection timing
        "speaker_verification": "off",  # off | soft | strict (needs an enrolled voiceprint)
        "speaker_reject_threshold": 0.25,  # soft: below this is confidently another speaker
        "speaker_accept_threshold": 0.45,  # strict: at or above this is the owner
        "barge_in_enabled": True,  # talk over Jarvis to interrupt (needs speaker verification)
        "barge_in_verify_ms": 300,  # voiced audio that must verify as the owner before TTS ducks
        "speaker_barge_in_threshold": 0.2,  # score of a short window mixed with Jarvis's own voice that counts as the owner

        # Wake word sound: early feedback while the wake word is spoken (the transcript still confirms it)
        "wake_sound_enabled": True,
        "wake_sound_model": "hey_jarvis",  # built-in model name, or a path to an openWakeWord .onnx file
        "wake_sound_threshold": 0.5,  # lower hears the wake word more readily but reacts to more sound-alikes

        # Intent Judge (LLM-based intent classification)
        # Always used when available, falls back to simple wake word detection
        "llm_thinking_enabled": False,  # Enable thinking/reasoning mode for chat (slower but may improve quality)
        # Fast tier: the small, quick model behind real-time work (voice
        # intent, tool routing, quick classifications). Empty = automatic:
        # DEFAULT_FAST_MODEL on the Ollama chat path, the chat model on an
        # OpenAI-compatible provider.
        "fast_model": "",
        # Tool-model mode: empty = off (the chat model chooses tools itself).
        "tool_model": "",
        "intent_judge_timeout_sec": 6.0,
        "intent_judge_thinking_enabled": False,  # Enable thinking for intent judge (adds latency to wake detection)

        # Transcript Buffer - used for both retention and context passed to intent judge
        # 120s (2 min) provides enough ambient speech context for intent judging
        # in group conversations. Separate from dialogue memory.
        "transcript_buffer_duration_sec": 120.0,

        # Memory & Dialogue
        # dialogue_memory_timeout drives the short-term memory window AND the forced
        # diary update interval. After a diary update, enrichment retrieves older context.
        "dialogue_memory_timeout": 300.0,
        "memory_enrichment_max_results": 3,
        "memory_enrichment_source": "all",  # "all", "diary", or "graph"
        # Tool carryover: cap re-injected prior tool turns + chars per entry.
        "tool_carryover_max_turns": 2,
        "tool_carryover_per_entry_chars": 1200,
        # None = auto (on for small models ≤7B, off for large). Set true/false to force.
        "memory_digest_enabled": None,
        # Distil raw tool results (e.g. webSearch extracts) into a short
        # attributed fact note for small models. Defaults to off: the extra
        # None = auto (on for small models ≤7B, off for large). Set true/false to force.
        # Auto-on for small models mitigates fetch_web_page's 50k-char payloads
        # blowing the 8192 num_ctx window before the main model sees them.
        "tool_result_digest_enabled": None,

        # Agentic Loop
        "agentic_max_turns": 8,
        "tool_selection_strategy": "llm",
        # Cap the number of toolSearchTool invocations per reply.
        "tool_search_max_calls": 3,
        # Task-list planner (see src/jarvis/reply/planner.spec.md). Runs on
        # the chat model; the fast tier resolves its steps for small models.
        "planner_enabled": True,
        "planner_timeout_sec": 3.0,

        # Stop Commands
        "stop_commands": ["stop", "quiet", "shush", "silence", "enough", "shut up"],

        # Location Services
        "location_enabled": True,
        "location_cache_minutes": 60,
        "location_ip_address": None,
        "location_auto_detect": True,
        # When behind CGNAT (100.64.0.0/10), attempt a privacy-light external DNS query to discover true public IP.
        # Uses a single OpenDNS resolver lookup of myip.opendns.com over DNS (no HTTP services). Disable to avoid any external request.
        "location_cgnat_resolve_public_ip": True,

        # Web Search
        "web_search_enabled": True,
        "brave_search_api_key": "",
        "wikipedia_fallback_enabled": True,

        # Dictation (hold-to-dictate, WisprFlow-like)
        "dictation_enabled": True,
        "dictation_hotkey": _default_dictation_hotkey(),
        "dictation_filler_removal": False,
        "dictation_thinking_enabled": False,  # Enable thinking for dictation filler removal (adds latency)
        "dictation_custom_dictionary": [],

        # Desktop app: open the Logs window when the app launches.
        "open_logs_on_startup": False,
        "ready_sound_enabled": True,
        "orb_colour": ORB_COLOURS[0],
        # Desktop app: ask GitHub for a newer release at start-up (read by desktop_app.updater). Off: offline first.
        "update_check_on_startup": False,

        # MCP Integration (external servers Jarvis can use). No defaults.
        "mcps": {},
    }


def export_example_config(include_db_path: bool = False) -> Dict[str, Any]:
    """Returns example config suitable for JSON export (with adjusted db_path)."""
    config = get_default_config().copy()
    if not include_db_path:
        # Use a user-friendly path for examples
        config["db_path"] = "~/.local/share/jarvis/jarvis.db"
    return config


def _check_numbers(merged: Dict[str, Any], defaults: Dict[str, Any]) -> None:
    """Validate before conversion, leaving hand-edited values intact on disk."""
    for key, default in defaults.items():
        cast = int if key == "tts_piper_speaker" else type(default)
        if cast not in (int, float):
            continue
        value = merged[key]
        if key in ("tts_rate", "tts_piper_speaker") and value in (None, "", "null"):
            continue
        try:
            if not isinstance(value, bool) and math.isfinite(cast(value)):
                continue
        except (TypeError, ValueError, OverflowError):
            pass
        merged[key] = default
        print(f"⚠️ Invalid number for {key}. Using its default.", flush=True)


def _voice_device(value: Any) -> Optional[str]:
    return None if value in (None, "", "default", "system") else str(value)


def configured_microphone() -> tuple[Optional[str], int, int]:
    """The input device, frame length and sample rate, without the rest of the settings.

    Loading them all resolves stored keys, which takes a quarter of a second the first time.
    """
    saved, defaults = read_config_file(), get_default_config()

    def number(key: str) -> int:
        try:
            return int(saved.get(key, defaults[key]))
        except (TypeError, ValueError, OverflowError):
            return defaults[key]

    return _voice_device(saved.get("voice_device")), number("vad_frame_ms"), number("sample_rate")


def configured_web_chat_port() -> int:
    """The saved chat port, before the daemon reports which one it bound."""
    default = get_default_config()["web_chat_port"]
    return _port(read_config_file().get("web_chat_port"), default)


def load_settings() -> Settings:
    # Load environment for debug toggles and optional config file path only
    load_dotenv(override=False)

    # Resolve config path
    cfg_path_env = os.environ.get("JARVIS_CONFIG_PATH")
    cfg_path = Path(cfg_path_env).expanduser() if cfg_path_env else default_config_path()
    cfg_dir = cfg_path.parent
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    # Load JSON configuration (non-debug settings)
    cfg_json = read_migrated_config(cfg_path)

    # Get defaults and merge with JSON (JSON wins)
    defaults = get_default_config()
    merged: Dict[str, Any] = {**defaults, **cfg_json}

    # A personality may name a voice: its paired voice settings win for this run (personality.spec.md).
    from .personality import effective as _effective_personality, normalise as _personality_name, voice_overrides
    _personality, _ = _effective_personality(merged.get("personality"), merged.get("personality_custom_text"))
    _paired_voice = voice_overrides(merged.get("personality_voices"), _personality, defaults)
    if _paired_voice:
        merged.update(_paired_voice)
        from .debug import debug_log
        debug_log(f"personality {_personality} voice applied ({', '.join(sorted(_paired_voice))})", "config")

    _check_numbers(merged, defaults)

    # Build Settings. Some fields support env var overrides.
    # Env overrides: JARVIS_VOICE_DEBUG, JARVIS_WHISPER_BACKEND
    voice_debug = os.environ.get("JARVIS_VOICE_DEBUG", "0") == "1"

    # Normalize/convert fields
    db_path = _expand_path(merged.get("db_path")) or _default_db_path()
    sqlite_vss_path = _expand_path(merged.get("sqlite_vss_path"))

    ollama_base_url = str(merged.get("ollama_base_url"))
    ollama_embed_model = str(merged.get("ollama_embed_model"))
    ollama_chat_model = str(merged.get("ollama_chat_model"))

    # Provider-aware fields. The two field sets are per-provider: the
    # ``ollama_*`` fields are authoritative when the provider is Ollama,
    # the ``llm_*`` / ``embedding_*`` fields when it is OpenAI-compatible.
    # Resolving the active model this way (rather than a blanket
    # ``llm_chat_model or ollama_chat_model``) keeps the Ollama model
    # picker — which writes ``ollama_chat_model`` — authoritative on the
    # Ollama path, so a stale ``llm_chat_model`` (e.g. promoted by the v2
    # migration) can never shadow it.
    llm_provider = str(merged.get("llm_provider", "ollama") or "ollama").strip().lower()
    if llm_provider not in ("ollama", "openai_compatible"):
        llm_provider = "ollama"
    llm_base_url = str(merged.get("llm_base_url", "") or "").strip() or ollama_base_url
    from .credentials import resolve as resolve_secret
    llm_api_key = resolve_secret("llm_api_key", merged.get("llm_api_key"))
    if llm_provider == "openai_compatible":
        llm_chat_model = str(merged.get("llm_chat_model", "") or "").strip() or ollama_chat_model
    else:
        llm_chat_model = ollama_chat_model
    embedding_provider_raw = str(merged.get("embedding_provider", "") or "").strip().lower()
    if embedding_provider_raw not in ("", "ollama", "openai_compatible"):
        embedding_provider_raw = ""
    embedding_provider = embedding_provider_raw
    embedding_base_url = str(merged.get("embedding_base_url", "") or "").strip()
    embedding_api_key = resolve_secret("embedding_api_key", merged.get("embedding_api_key"))
    # Effective embedding provider inherits the chat provider when unset.
    _effective_embed_provider = embedding_provider or llm_provider
    if _effective_embed_provider == "openai_compatible":
        embedding_model = str(merged.get("embedding_model", "") or "").strip() or ollama_embed_model
    else:
        embedding_model = ollama_embed_model
    use_stdin = bool(merged.get("use_stdin", False))
    tts_enabled = bool(merged.get("tts_enabled", True))
    tts_engine = str(merged.get("tts_engine", "piper")).lower()
    if tts_engine not in ("piper", "kokoro", "chatterbox"):
        tts_engine = "piper"  # Default to piper if invalid value
    tts_voice_val = merged.get("tts_voice")
    tts_voice = None if tts_voice_val in (None, "", "null") else str(tts_voice_val)
    tts_rate_val = merged.get("tts_rate")
    try:
        tts_rate = None if tts_rate_val in (None, "", "null") else int(tts_rate_val)
    except Exception:
        tts_rate = None
    tts_chatterbox_device = str(merged.get("tts_chatterbox_device", "cuda")).lower()
    if tts_chatterbox_device not in ("cuda", "auto", "cpu"):
        tts_chatterbox_device = "cuda"  # Default to cuda if invalid value
    tts_chatterbox_audio_prompt = _expand_path(merged.get("tts_chatterbox_audio_prompt"))
    tts_chatterbox_exaggeration = float(merged.get("tts_chatterbox_exaggeration", 0.5))
    tts_chatterbox_cfg_weight = float(merged.get("tts_chatterbox_cfg_weight", 0.5))

    # Piper TTS settings
    tts_piper_model_path = _expand_path(merged.get("tts_piper_model_path"))
    tts_piper_speaker_val = merged.get("tts_piper_speaker")
    try:
        tts_piper_speaker = None if tts_piper_speaker_val in (None, "", "null") else int(tts_piper_speaker_val)
    except Exception:
        tts_piper_speaker = None
    tts_piper_length_scale = float(merged.get("tts_piper_length_scale", 0.65))
    tts_piper_noise_scale = float(merged.get("tts_piper_noise_scale", 0.8))
    tts_piper_noise_w = float(merged.get("tts_piper_noise_w", 1.0))
    tts_piper_sentence_silence = float(merged.get("tts_piper_sentence_silence", 0.2))
    from .output.kokoro import KOKORO_DEFAULT_VOICE, KOKORO_SPEED_RANGE, KOKORO_VOICES
    from .output.piper_voices import PIPER_DEFAULT_VOICE, piper_voice
    tts_piper_voice = str(merged.get("tts_piper_voice") or PIPER_DEFAULT_VOICE)
    if piper_voice(tts_piper_voice) is None:
        tts_piper_voice = PIPER_DEFAULT_VOICE
    tts_kokoro_voice = str(merged.get("tts_kokoro_voice") or KOKORO_DEFAULT_VOICE)
    if tts_kokoro_voice not in KOKORO_VOICES:
        tts_kokoro_voice = KOKORO_DEFAULT_VOICE
    try:
        tts_kokoro_speed = float(merged.get("tts_kokoro_speed", 1.0))
    except (TypeError, ValueError):
        tts_kokoro_speed = 1.0
    tts_kokoro_speed = max(KOKORO_SPEED_RANGE[0], min(KOKORO_SPEED_RANGE[1], tts_kokoro_speed))
    tts_kokoro_device = str(merged.get("tts_kokoro_device", "gpu")).lower()
    if tts_kokoro_device not in ("gpu", "cpu"):
        tts_kokoro_device = "gpu"

    voice_device = _voice_device(merged.get("voice_device"))
    voice_collect_seconds = float(merged.get("voice_collect_seconds", 1.0))
    voice_max_collect_seconds = float(merged.get("voice_max_collect_seconds", 180.0))
    voice_wake_wait_seconds = float(merged.get("voice_wake_wait_seconds", 4.5))
    # A blank wake word would match every utterance, so it falls back to the default.
    wake_word = _text(merged.get("wake_word"), defaults["wake_word"]).lower()
    if wake_word != str(merged.get("wake_word") or "").strip().lower():
        from .debug import debug_log
        debug_log("wake_word is blank or not text; using the default wake word", "config")
    wake_aliases = [a.strip().lower() for a in _ensure_list(merged.get("wake_aliases")) if a.strip()]
    wake_fuzzy_ratio = float(merged.get("wake_fuzzy_ratio", 0.78))
    wake_sound_enabled = bool(merged.get("wake_sound_enabled", True))
    wake_sound_model = str(merged.get("wake_sound_model") or "").strip() or defaults["wake_sound_model"]
    try:
        wake_sound_threshold = min(0.95, max(0.05, float(merged.get("wake_sound_threshold"))))
    except (TypeError, ValueError):
        wake_sound_threshold = defaults["wake_sound_threshold"]
    whisper_model = _expand_model_reference(merged.get("whisper_model")) or "medium"
    whisper_backend = os.environ.get("JARVIS_WHISPER_BACKEND", "").lower() or str(merged.get("whisper_backend", "auto")).lower()
    if whisper_backend not in ("auto", "mlx", "faster-whisper"):
        whisper_backend = "auto"
    whisper_device = str(merged.get("whisper_device", "auto")).lower()
    if whisper_device not in ("cuda", "auto", "cpu"):
        whisper_device = "auto"
    whisper_compute_type = str(merged.get("whisper_compute_type", "int8"))
    voice_min_energy = float(merged.get("voice_min_energy", 0.02))
    vad_enabled = bool(merged.get("vad_enabled", True))
    speech_detector = str(merged.get("speech_detector")).strip().lower()
    if speech_detector not in ("auto", "webrtc", "silero"):
        speech_detector = defaults["speech_detector"]
    vad_aggressiveness = int(merged.get("vad_aggressiveness", 2))
    vad_frame_ms = int(merged.get("vad_frame_ms", 20))
    vad_pre_roll_ms = int(merged.get("vad_pre_roll_ms", 240))
    endpoint_silence_ms = int(merged.get("endpoint_silence_ms", 600))
    max_utterance_ms = int(merged.get("max_utterance_ms", 12000))
    tts_max_utterance_ms = int(merged.get("tts_max_utterance_ms", 3000))
    sample_rate = int(merged.get("sample_rate", 16000))
    hot_window_enabled = bool(merged.get("hot_window_enabled", True))
    hot_window_seconds = float(merged.get("hot_window_seconds", 3.0))
    low_power_mode = bool(merged.get("low_power_mode", False))
    echo_energy_threshold = float(merged.get("echo_energy_threshold", 2.0))
    echo_tolerance = float(merged.get("echo_tolerance", 0.3))
    speaker_verification = str(merged.get("speaker_verification", "off") or "off").strip().lower()
    if speaker_verification not in ("off", "soft", "strict"):
        speaker_verification = "off"
    speaker_reject_threshold = float(merged.get("speaker_reject_threshold", 0.25))
    speaker_accept_threshold = float(merged.get("speaker_accept_threshold", 0.45))
    barge_in_enabled = bool(merged.get("barge_in_enabled", True))
    barge_in_verify_ms = int(merged.get("barge_in_verify_ms", 300))
    speaker_barge_in_threshold = float(merged.get("speaker_barge_in_threshold", 0.2))

    # Fast tier — the small, warm model behind the real-time classification
    # passes (see the Model tiers table in llm.spec.md for the context
    # list). An explicit value wins; the
    # automatic default is the small Ollama pull on the Ollama chat path and
    # the active chat model on an OpenAI-compatible provider, where that
    # pull-name does not exist and the chat model is the one name the user's
    # server is known to serve.
    fast_model = str(merged.get("fast_model", "") or "").strip()
    if not fast_model:
        fast_model = (
            llm_chat_model if llm_provider == "openai_compatible" else DEFAULT_FAST_MODEL
        )
    tool_model = str(merged.get("tool_model", "") or "").strip()
    llm_thinking_enabled = bool(merged.get("llm_thinking_enabled", False))
    intent_judge_thinking_enabled = bool(merged.get("intent_judge_thinking_enabled", False))
    dictation_thinking_enabled = bool(merged.get("dictation_thinking_enabled", False))
    intent_judge_timeout_sec = float(merged.get("intent_judge_timeout_sec", 6.0))

    # Transcript Buffer - ambient speech context for intent judge (separate from dialogue)
    transcript_buffer_duration_sec = float(merged.get("transcript_buffer_duration_sec", 120.0))

    # Dialogue memory window and forced diary update share this duration
    dialogue_memory_timeout = float(merged.get("dialogue_memory_timeout", 300.0))
    memory_enrichment_max_results = int(merged.get("memory_enrichment_max_results", 3))
    memory_enrichment_source = str(merged.get("memory_enrichment_source", "all")).lower()
    if memory_enrichment_source not in ("all", "diary", "graph"):
        memory_enrichment_source = "all"
    tool_carryover_max_turns = max(0, int(merged.get("tool_carryover_max_turns", 2)))
    tool_carryover_per_entry_chars = max(200, int(merged.get("tool_carryover_per_entry_chars", 1200)))
    _digest_raw = merged.get("memory_digest_enabled", None)
    memory_digest_enabled: Optional[bool]
    if _digest_raw is None:
        memory_digest_enabled = None
    else:
        memory_digest_enabled = bool(_digest_raw)
    _tool_digest_raw = merged.get("tool_result_digest_enabled", None)
    tool_result_digest_enabled: Optional[bool]
    if _tool_digest_raw is None:
        tool_result_digest_enabled = None
    else:
        tool_result_digest_enabled = bool(_tool_digest_raw)
    agentic_max_turns = int(merged.get("agentic_max_turns", 8))
    tool_selection_strategy = str(merged.get("tool_selection_strategy", "llm")).lower()
    if tool_selection_strategy not in ("all", "keyword", "embedding", "llm"):
        tool_selection_strategy = "llm"
    planner_enabled = bool(merged.get("planner_enabled", True))
    try:
        planner_timeout_sec = float(merged.get("planner_timeout_sec", 3.0))
    except (TypeError, ValueError):
        planner_timeout_sec = 3.0
    try:
        tool_search_max_calls = int(merged.get("tool_search_max_calls", 3))
    except (TypeError, ValueError):
        tool_search_max_calls = 3
    if tool_search_max_calls < 0:
        tool_search_max_calls = 0
    location_enabled = bool(merged.get("location_enabled", True))
    location_cache_minutes = int(merged.get("location_cache_minutes", 60))
    location_ip_address_val = merged.get("location_ip_address")
    location_ip_address = None if location_ip_address_val in (None, "", "null") else str(location_ip_address_val)
    location_auto_detect = bool(merged.get("location_auto_detect", True))
    location_cgnat_resolve_public_ip = bool(merged.get("location_cgnat_resolve_public_ip", True))
    web_search_enabled = bool(merged.get("web_search_enabled", True))
    brave_search_api_key = resolve_secret("brave_search_api_key", merged.get("brave_search_api_key"))
    wikipedia_fallback_enabled = bool(merged.get("wikipedia_fallback_enabled", True))
    dictation_enabled = bool(merged.get("dictation_enabled", True))
    dictation_hotkey = str(merged.get("dictation_hotkey", _default_dictation_hotkey())).strip()
    dictation_filler_removal = bool(merged.get("dictation_filler_removal", False))
    raw_dict = merged.get("dictation_custom_dictionary", [])
    dictation_custom_dictionary = list(raw_dict) if isinstance(raw_dict, list) else []
    mcps = _ensure_dict(merged.get("mcps"))
    whisper_min_confidence = float(merged.get("whisper_min_confidence", 0.3))
    whisper_no_speech_threshold = float(merged.get("whisper_no_speech_threshold", 0.5))
    whisper_min_audio_duration = float(merged.get("whisper_min_audio_duration", 0.15))
    llm_chat_timeout_sec = float(merged.get("llm_chat_timeout_sec", 45.0))
    llm_tools_timeout_sec = float(merged.get("llm_tools_timeout_sec", 300.0))
    llm_digest_timeout_sec = float(merged.get("llm_digest_timeout_sec", 8.0))
    llm_embedding_timeout_sec = float(merged.get("llm_embedding_timeout_sec", 60.0))

    return Settings(
        reply_mode=_reply_mode(merged.get("reply_mode", "local")),
        early_cloud_requests=merged.get("early_cloud_requests") is True,
        speak_replies_early=merged.get("speak_replies_early") is True,
        codex_enabled=merged.get("codex_enabled") is True,
        claude_enabled=merged.get("claude_enabled") is True,
        claude_model=_text(merged.get("claude_model"), defaults["claude_model"]),
        # Empty (or null) is the model's own default effort, as Settings offers it.
        claude_effort=(merged.get("claude_effort") or "").strip().lower()
        if isinstance(merged.get("claude_effort"), (str, type(None))) else defaults["claude_effort"],
        claude_executable=_text(merged.get("claude_executable"), defaults["claude_executable"]),
        claude_timeout_sec=_bounded_number(merged.get("claude_timeout_sec", 90.0), 90.0, 5.0),
        claude_queue_limit=_bounded_number(merged.get("claude_queue_limit", 1), 1, 0, int),
        claude_share_recent_dialogue=bool(merged.get("claude_share_recent_dialogue", True)),
        claude_recent_dialogue_messages=_bounded_number(merged.get("claude_recent_dialogue_messages", 6), 6, 0, int),
        claude_share_desktop_referents=bool(merged.get("claude_share_desktop_referents", True)),
        claude_share_foreground_window=bool(merged.get("claude_share_foreground_window", True)),
        claude_share_selected_text=merged.get("claude_share_selected_text") is True,
        claude_share_long_term_memory=merged.get("claude_share_long_term_memory", False) is True,
        claude_share_calendar=merged.get("claude_share_calendar", False) is True,
        claude_share_email=merged.get("claude_share_email", False) is True,
        claude_share_document_search=merged.get("claude_share_document_search", False) is True,
        claude_share_activity_log=merged.get("claude_share_activity_log", False) is True,
        claude_share_smarthome=merged.get("claude_share_smarthome", False) is True,
        claude_share_lists_reminders=bool(merged.get("claude_share_lists_reminders", True)),
        claude_max_tool_calls=_bounded_number(merged.get("claude_max_tool_calls", 8), 8, 1, int),
        api_enabled=merged.get("api_enabled") is True,
        api_display_name=_text(merged.get("api_display_name"), ""),
        api_base_url=_text(merged.get("api_base_url"), ""),
        api_model=_text(merged.get("api_model"), ""),
        api_reasoning_effort=_text(merged.get("api_reasoning_effort"), "").lower(),
        api_timeout_sec=_bounded_number(merged.get("api_timeout_sec", 90.0), 90.0, 5.0),
        api_queue_limit=_bounded_number(merged.get("api_queue_limit", 1), 1, 0, int),
        api_share_recent_dialogue=merged.get("api_share_recent_dialogue", True) is True,
        api_recent_dialogue_messages=_bounded_number(merged.get("api_recent_dialogue_messages", 6), 6, 0, int),
        api_share_desktop_referents=merged.get("api_share_desktop_referents", True) is True,
        api_share_foreground_window=merged.get("api_share_foreground_window", True) is True,
        api_share_selected_text=merged.get("api_share_selected_text") is True,
        api_share_long_term_memory=merged.get("api_share_long_term_memory", False) is True,
        api_share_calendar=merged.get("api_share_calendar", False) is True,
        api_share_email=merged.get("api_share_email", False) is True,
        api_share_document_search=merged.get("api_share_document_search", False) is True,
        api_share_activity_log=merged.get("api_share_activity_log", False) is True,
        api_share_smarthome=merged.get("api_share_smarthome", False) is True,
        api_share_lists_reminders=merged.get("api_share_lists_reminders", True) is True,
        api_max_tool_calls=_bounded_number(merged.get("api_max_tool_calls", 8), 8, 1, int),
        codex_model=_text(merged.get("codex_model"), defaults["codex_model"]),
        codex_reasoning_effort=_text(merged.get("codex_reasoning_effort"),
                                     defaults["codex_reasoning_effort"]).lower(),
        codex_service_tier=_text(merged.get("codex_service_tier"), defaults["codex_service_tier"]).lower(),
        whisper_hints_enabled=bool(merged.get("whisper_hints_enabled", False)),
        whisper_hint_words=_string_list(merged.get("whisper_hint_words"), defaults["whisper_hint_words"]),
        whisper_language=_text(merged.get("whisper_language"), defaults["whisper_language"]).lower(),
        codex_executable=_text(merged.get("codex_executable"), defaults["codex_executable"]),
        codex_timeout_sec=_bounded_number(merged.get("codex_timeout_sec", 90.0), 90.0, 5.0),
        codex_queue_limit=_bounded_number(merged.get("codex_queue_limit", 1), 1, 0, int),
        codex_share_recent_dialogue=bool(merged.get("codex_share_recent_dialogue", True)),
        codex_recent_dialogue_messages=_bounded_number(merged.get("codex_recent_dialogue_messages", 6), 6, 0, int),
        codex_share_desktop_referents=bool(merged.get("codex_share_desktop_referents", True)),
        codex_share_foreground_window=bool(merged.get("codex_share_foreground_window", True)),
        codex_share_selected_text=merged.get("codex_share_selected_text") is True,
        codex_share_long_term_memory=merged.get("codex_share_long_term_memory", False) is True,
        codex_share_calendar=merged.get("codex_share_calendar", False) is True,
        codex_share_email=merged.get("codex_share_email", False) is True,
        codex_share_document_search=merged.get("codex_share_document_search", False) is True,
        codex_share_activity_log=merged.get("codex_share_activity_log", False) is True,
        codex_share_smarthome=merged.get("codex_share_smarthome", False) is True,
        codex_share_lists_reminders=bool(merged.get("codex_share_lists_reminders", True)),
        codex_max_tool_calls=_bounded_number(merged.get("codex_max_tool_calls", 8), 8, 1, int),
        activity_log_enabled=merged.get("activity_log_enabled") is True,
        activity_log_paused=merged.get("activity_log_paused") is True,
        activity_log_retention_days=_bounded_number(merged.get("activity_log_retention_days", 30), 30, 1, int),
        activity_log_idle_after_sec=_bounded_number(merged.get("activity_log_idle_after_sec", 300.0), 300.0, 30.0),
        activity_log_excluded_processes=_string_list(merged.get("activity_log_excluded_processes"),
                                                     defaults["activity_log_excluded_processes"]),
        activity_log_private_title_markers=_string_list(merged.get("activity_log_private_title_markers"),
                                                        defaults["activity_log_private_title_markers"]),
        document_search_enabled=merged.get("document_search_enabled") is True,
        document_search_folders=_string_list(merged.get("document_search_folders"),
                                             defaults["document_search_folders"]),
        document_search_max_file_mb=_bounded_number(merged.get("document_search_max_file_mb", 20), 20, 1, int),
        document_search_rescan_minutes=_bounded_number(merged.get("document_search_rescan_minutes", 60), 60, 5,
                                                       int),
        calendar_enabled=merged.get("calendar_enabled") is True,
        calendar_sources=_named_entries(merged.get("calendar_sources"), _CALENDAR_SOURCE_FIELDS),
        calendar_cache_minutes=_bounded_number(merged.get("calendar_cache_minutes", 15), 15, 0, int),
        email_enabled=merged.get("email_enabled") is True,
        email_accounts=_named_entries(merged.get("email_accounts"), _EMAIL_ACCOUNT_FIELDS),
        **{key: _text(merged.get(key), default).strip() for key, default in BUILT_IN_OAUTH_CLIENTS.items()},
        screen_awareness_enabled=merged.get("screen_awareness_enabled", True) is True,
        file_delete_enabled=merged.get("file_delete_enabled") is True,
        autopilot_enabled=merged.get("autopilot_enabled") is True,
        autopilot_hotkey=_text(merged.get("autopilot_hotkey"), "").strip(),
        autopilot_excluded_apps=_string_list(merged.get("autopilot_excluded_apps"), []),
        autopilot_idle_minutes=_within(merged.get("autopilot_idle_minutes"), 5, 1, 120, int),
        autopilot_max_steps=_within(merged.get("autopilot_max_steps"), 25, 1, 200, int),
        **_autopilot_model_settings(merged, defaults),
        **_gesture_snap_settings(merged, defaults),
        remote_access_enabled=merged.get("remote_access_enabled") is True,
        remote_access_host=_text(merged.get("remote_access_host"), defaults["remote_access_host"]),
        remote_access_port=_port(merged.get("remote_access_port"), defaults["remote_access_port"]),
        remote_access_allow_confirm=bool(merged.get("remote_access_allow_confirm", True)),
        remote_access_quick_actions=_string_list(merged.get("remote_access_quick_actions"),
                                                 defaults["remote_access_quick_actions"]),
        remote_access_tls_cert=_text(merged.get("remote_access_tls_cert"), ""),
        remote_access_tls_key=_text(merged.get("remote_access_tls_key"), ""),
        remote_access_tls_host=_text(merged.get("remote_access_tls_host"), ""),
        voice_link_enabled=merged.get("voice_link_enabled") is True,
        voice_link_host=_text(merged.get("voice_link_host"), defaults["voice_link_host"]),
        voice_link_port=_port(merged.get("voice_link_port"), defaults["voice_link_port"]),
        voice_link_voice=_text(merged.get("voice_link_voice"), ""),
        voice_link_location=_text(merged.get("voice_link_location"), ""),
        appearance=appearance_choice(merged.get("appearance")),
        web_chat_port=_port(merged.get("web_chat_port"), defaults["web_chat_port"]),
        fast_commands_enabled=bool(merged.get('fast_commands_enabled', True)),
        fast_commands_locales=[locale.casefold().replace('_', '-').split('-')[0]
                              for locale in merged.get('fast_commands_locales', ['en'])
                              if isinstance(locale, str)]
        if isinstance(merged.get('fast_commands_locales', ['en']), list) else ['en'],
        extensions_enabled=[name.strip() for name in merged.get("extensions_enabled") or []
                            if isinstance(name, str) and name.strip()]
        if isinstance(merged.get("extensions_enabled"), list) else [],
        extensions_dir=_text(merged.get("extensions_dir"), ""),
        personality=_personality_name(merged.get("personality")),
        personality_custom_text=(merged.get("personality_custom_text")
                                 if isinstance(merged.get("personality_custom_text"), str) else ""),
        personality_voices=(merged.get("personality_voices")
                            if isinstance(merged.get("personality_voices"), dict) else {}),
        windows_tools_enabled=bool(merged.get("windows_tools_enabled", True)),
        windows_app_aliases={key: value for key, value in merged.get("windows_app_aliases", {}).items()
                             if isinstance(key, str) and isinstance(value, str) and key.strip() and value.strip()}
        if isinstance(merged.get("windows_app_aliases"), dict) else {},
        windows_path_aliases=_path_aliases(merged.get("windows_path_aliases")),
        windows_monitor_aliases=_monitor_aliases(merged.get("windows_monitor_aliases")),
        windows_audio_aliases=_monitor_aliases(merged.get("windows_audio_aliases")),
        windows_window_zones=_window_zones(merged.get("windows_window_zones")),
        windows_workspaces=_workspaces(merged.get("windows_workspaces")),
        routines=merged.get("routines") if isinstance(merged.get("routines"), dict) else {},
        windows_fancyzones_enabled=bool(merged.get("windows_fancyzones_enabled", True)),
        roku_host=merged.get("roku_host", "").strip() if isinstance(merged.get("roku_host", ""), str) else "",
        smarthome_enabled=merged.get("smarthome_enabled") is True,
        smarthome_ha_url=_text(merged.get("smarthome_ha_url"), "").strip(),
        smarthome_ha_verify_tls=merged.get("smarthome_ha_verify_tls", True) is not False,
        smarthome_mqtt_host=_text(merged.get("smarthome_mqtt_host"), "").strip(),
        smarthome_mqtt_port=_port(cfg_json.get("smarthome_mqtt_port"), defaults["smarthome_mqtt_port"]),
        smarthome_mqtt_username=_text(merged.get("smarthome_mqtt_username"), "").strip(),
        smarthome_mqtt_tls=merged.get("smarthome_mqtt_tls") is True,
        smarthome_mqtt_discovery_prefix=(_text(merged.get("smarthome_mqtt_discovery_prefix"), "").strip().strip("/")
                                         or defaults["smarthome_mqtt_discovery_prefix"]),
        smarthome_mqtt_hidden=_string_list(merged.get("smarthome_mqtt_hidden"), []),
        smarthome_confirm_devices=_string_list(merged.get("smarthome_confirm_devices"), []),
        apple_music_enabled=merged.get("apple_music_enabled") is True,
        apple_music_country=_store_country(merged.get("apple_music_country")),
        tts_pc_speakers_enabled=bool(merged.get("tts_pc_speakers_enabled", True)),
        # Database & Storage
        db_path=db_path,
        sqlite_vss_path=sqlite_vss_path,

        # LLM & AI Models — provider-aware
        llm_provider=llm_provider,
        llm_base_url=llm_base_url,
        llm_api_key=llm_api_key,
        llm_chat_model=llm_chat_model,
        embedding_provider=embedding_provider,
        embedding_base_url=embedding_base_url,
        embedding_api_key=embedding_api_key,
        embedding_model=embedding_model,
        ollama_base_url=ollama_base_url,
        ollama_embed_model=ollama_embed_model,
        ollama_chat_model=ollama_chat_model,
        llm_chat_timeout_sec=llm_chat_timeout_sec,
        llm_num_ctx=int(merged["llm_num_ctx"]),
        llm_keep_alive=_keep_alive(merged.get("llm_keep_alive"), defaults["llm_keep_alive"]),
        llm_routing_timeout_sec=float(merged["llm_routing_timeout_sec"]),
        llm_tools_timeout_sec=llm_tools_timeout_sec,
        llm_digest_timeout_sec=llm_digest_timeout_sec,
        llm_embedding_timeout_sec=llm_embedding_timeout_sec,

        # Profiles & Behavior
        use_stdin=use_stdin,
        voice_debug=voice_debug,

        # Text-to-Speech
        tts_enabled=tts_enabled,
        tts_engine=tts_engine,
        tts_voice=tts_voice,
        tts_rate=tts_rate,
        tts_chatterbox_device=tts_chatterbox_device,
        tts_chatterbox_audio_prompt=tts_chatterbox_audio_prompt,
        tts_chatterbox_exaggeration=tts_chatterbox_exaggeration,
        tts_chatterbox_cfg_weight=tts_chatterbox_cfg_weight,

        # Piper TTS
        tts_piper_model_path=tts_piper_model_path,
        tts_piper_speaker=tts_piper_speaker,
        tts_piper_length_scale=tts_piper_length_scale,
        tts_piper_noise_scale=tts_piper_noise_scale,
        tts_piper_noise_w=tts_piper_noise_w,
        tts_piper_sentence_silence=tts_piper_sentence_silence,
        tts_piper_voice=tts_piper_voice,

        # Kokoro TTS
        tts_kokoro_voice=tts_kokoro_voice,
        tts_kokoro_speed=tts_kokoro_speed,
        tts_kokoro_device=tts_kokoro_device,

        # Voice Input & Audio
        voice_device=voice_device,
        sample_rate=sample_rate,
        voice_min_energy=voice_min_energy,

        # Voice Collection & Timing
        voice_collect_seconds=voice_collect_seconds,
        voice_max_collect_seconds=voice_max_collect_seconds,
        voice_wake_wait_seconds=voice_wake_wait_seconds,

        # Wake Word Detection
        wake_word=wake_word,
        wake_aliases=wake_aliases,
        wake_fuzzy_ratio=wake_fuzzy_ratio,
        wake_sound_enabled=wake_sound_enabled,
        wake_sound_model=wake_sound_model,
        wake_sound_threshold=wake_sound_threshold,

        # Whisper Speech Recognition
        whisper_model=whisper_model,
        whisper_backend=whisper_backend,
        whisper_device=whisper_device,
        whisper_compute_type=whisper_compute_type,
        whisper_min_confidence=whisper_min_confidence,
        whisper_no_speech_threshold=whisper_no_speech_threshold,
        whisper_min_audio_duration=whisper_min_audio_duration,

        # Voice Activity Detection (VAD)
        vad_enabled=vad_enabled,
        speech_detector=speech_detector,
        vad_aggressiveness=vad_aggressiveness,
        vad_frame_ms=vad_frame_ms,
        vad_pre_roll_ms=vad_pre_roll_ms,
        endpoint_silence_ms=endpoint_silence_ms,
        max_utterance_ms=max_utterance_ms,
        tts_max_utterance_ms=tts_max_utterance_ms,

        # UI/UX Features
        hot_window_enabled=hot_window_enabled,
        hot_window_seconds=hot_window_seconds,
        low_power_mode=low_power_mode,
        echo_energy_threshold=echo_energy_threshold,
        echo_tolerance=echo_tolerance,
        speaker_verification=speaker_verification,
        speaker_reject_threshold=speaker_reject_threshold,
        speaker_accept_threshold=speaker_accept_threshold,
        barge_in_enabled=barge_in_enabled,
        barge_in_verify_ms=barge_in_verify_ms,
        speaker_barge_in_threshold=speaker_barge_in_threshold,
        # Fast tier (voice intent, tool routing, quick classifications)
        fast_model=fast_model,
        tool_model=tool_model,
        llm_thinking_enabled=llm_thinking_enabled,
        intent_judge_thinking_enabled=intent_judge_thinking_enabled,
        dictation_thinking_enabled=dictation_thinking_enabled,
        intent_judge_timeout_sec=intent_judge_timeout_sec,

        # Transcript Buffer
        transcript_buffer_duration_sec=transcript_buffer_duration_sec,

        # Memory & Dialogue
        dialogue_memory_timeout=dialogue_memory_timeout,
        memory_enrichment_max_results=memory_enrichment_max_results,
        memory_enrichment_source=memory_enrichment_source,
        tool_carryover_max_turns=tool_carryover_max_turns,
        tool_carryover_per_entry_chars=tool_carryover_per_entry_chars,
        memory_digest_enabled=memory_digest_enabled,
        tool_result_digest_enabled=tool_result_digest_enabled,
        agentic_max_turns=agentic_max_turns,
        tool_selection_strategy=tool_selection_strategy,
        tool_search_max_calls=tool_search_max_calls,
        planner_enabled=planner_enabled,
        planner_timeout_sec=planner_timeout_sec,

        # Location Services
        location_enabled=location_enabled,
        location_cache_minutes=location_cache_minutes,
        location_ip_address=location_ip_address,
        location_auto_detect=location_auto_detect,
        location_cgnat_resolve_public_ip=location_cgnat_resolve_public_ip,

        # Web Search
        web_search_enabled=web_search_enabled,
        brave_search_api_key=brave_search_api_key,
        wikipedia_fallback_enabled=wikipedia_fallback_enabled,

        # Dictation
        dictation_enabled=dictation_enabled,
        dictation_hotkey=dictation_hotkey,
        dictation_filler_removal=dictation_filler_removal,
        dictation_custom_dictionary=dictation_custom_dictionary,

        # MCP Integration
        mcps=mcps,
    )
