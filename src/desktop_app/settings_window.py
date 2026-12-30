"""
Jarvis Settings Window

Auto-generated settings UI driven by config metadata.
Reads/writes config.json directly and groups settings by category.
"""

from __future__ import annotations

import re
from itertools import groupby
from functools import partial
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QWidget,
    QLabel, QLineEdit, QSpinBox, QDoubleSpinBox, QCheckBox,
    QComboBox, QScrollArea, QGroupBox, QFormLayout, QGridLayout, QPushButton,
    QMessageBox, QSizePolicy, QListView, QListWidget, QListWidgetItem,
    QStackedWidget, QInputDialog, QFrame, QPlainTextEdit,
    QStyle, QStyledItemDelegate, QStyleOptionViewItem,
)
from PyQt6.QtCore import QUrl, Qt, QSize, QTimer, QEvent, pyqtSignal, QRect, QRectF
from PyQt6.QtGui import QDesktopServices, QPainter, QColor, QPen, QShortcut, QKeySequence

from jarvis import api_connection, credentials
from jarvis.autopilot import diagnostics
from jarvis.config import (
    LIVE_ASSISTANT_KEYS, ORB_COLOURS, get_default_config,
    _config_path as default_config_path, _load_json, read_migrated_config, update_config_values,
    API_REASONING_EFFORTS, SUPPORTED_CHAT_MODELS, TOOL_USE_CHAT_MODELS,
)
from jarvis.debug import debug_log
from jarvis.output.kokoro import KOKORO_SPEED_RANGE, KOKORO_VOICES
from jarvis.output.piper_voices import piper_voices
from jarvis.voice_link.voices import voice_choices as voice_link_choices
from jarvis.system_prompt import MAX_CUSTOM_CHARS
from desktop_app.qt_worker import KeepAliveWorker
from desktop_app.themes import apply_theme, divider, window_heading, link, set_role
from desktop_app.mcp_catalogue import CATALOGUE, CATALOGUE_BY_NAME, MCPEntry


# ---------------------------------------------------------------------------
# Config field metadata
# ---------------------------------------------------------------------------

@dataclass
class FieldMeta:
    """Metadata for a single config field."""
    key: str
    label: str
    description: str
    category: str
    field_type: str  # "bool", "int", "float", "str", "text", "secret", "choice", "device", "list"
    choices: Optional[List[tuple[str, str]]] = None  # [(value, display), ...]
    min_val: Optional[float] = None
    max_val: Optional[float] = None
    step: Optional[float] = None
    suffix: Optional[str] = None
    nullable: bool = False  # Whether None/"" is a valid value (shows "Default" option)
    section: str = ""  # Heading the field sits under on its page
    advanced: bool = False  # Under More options within the section
    # Shown only while this returns True; it reads other fields' current values through ``get(key)``.
    shown_when: Optional[Callable[[Callable[[str], Any]], bool]] = None
    column: str = ""  # Provider identifier for the privacy table
    required: bool = False


# Categories and their display order
CATEGORIES = [
    ("general", "General"), ("assistant", "Assistant"), ("voice", "Voice"), ("privacy", "Privacy"),
    ("connections", "Connections"), ("computer", "Computer control"), ("advanced", "Advanced"),
]
PROVIDERS = {"codex": "ChatGPT", "claude": "Claude", "api": "Custom API"}
RECIPIENTS = {"codex": "OpenAI", "claude": "Anthropic", "api": "your API provider"}
SHARING = {
    "share_recent_dialogue": ("Recent conversation", "Send the last few redacted messages."),
    "share_foreground_window": ("Current window", "Send the app, display, window identifier and state. Never its title."),
    "share_desktop_referents": ("Recent desktop actions", "Send window and device details, media app and clipboard type."),
    "share_selected_text": ("Edit selected text", "Allow a local preview by voice. Both versions stay on this PC."),
    "share_long_term_memory": ("Diary, facts and meals", "Off by default. Search diary summaries and remembered facts. Read or change your meal log and saved file and folder names."),
    "share_lists_reminders": ("Reminders, lists and notes", "Read or change timers, alarms, reminders, lists and notes."),
    "share_calendar": ("Calendar", "Read events, times and locations."),
    "share_email": ("Email", "Read senders, subjects and message text."),
    "share_document_search": ("Documents", "Search passages, including file names and paths."),
    "share_activity_log": ("Activity log", "Read app names, window titles, times and opened file names and paths."),
    "share_smarthome": ("Smart home", "See device names, rooms and states and control devices."),
}
SEARCH_ALIASES = {
    "appearance": "theme colour colors night day match system light dark",
    "reply_mode": "who answers chatgpt codex claude anthropic openai api offline provider",
    "hot_window_enabled": "follow up conversation keep listening",
    "voice_device": "mic audio input", "speaker_verification": "enrolment voiceprint recognise me",
    "tts_engine": "speak speech voice output preview", "web_chat_port": "chat port localhost",
    "fast_commands_enabled": "fast path shortcuts", "gesture_snap_enabled": "hand camera webcam",
    "remote_access_enabled": "mobile phone pair tablet", "dictation_hotkey": "keyboard shortcut",
    "calendar_enabled": "accounts sign in outlook google microsoft", "email_enabled": "gmail imap inbox accounts",
    "document_search_enabled": "index folders files",
    "autopilot_enabled": "skydive computer use agent guide control mouse keyboard screen", "activity_log_enabled": "history tracking privacy",
}


def fields_for_platform(fields, platform):
    """Remove unavailable controls from the form, without touching the underlying values."""
    store = credentials.store_name(platform)
    result = []
    for fm in fields:
        if platform != "win32" and (fm.key == "ready_sound_enabled"
                                    or fm.key.startswith(("windows_", "activity_log_", "gesture_snap_", "apple_music_"))
                                    or fm.key.endswith(("_share_activity_log", "_share_foreground_window", "_share_selected_text"))):
            continue
        description = fm.description.replace("Windows Credential Manager", store).replace("PC", "computer")
        result.append(replace(fm, description=description))
    return result


CONFIG_ONLY_WINDOWS_KEYS = (
    "windows_workspaces",
    "routines",
    "windows_app_aliases",
    "windows_path_aliases",
    "windows_monitor_aliases",
    "windows_audio_aliases",
    "windows_window_zones",
)
CONFIG_ONLY_WINDOWS_SPECS = (
    "src/jarvis/platform/windows/workspaces.spec.md",
    "src/jarvis/routines/routines.spec.md",
    "src/jarvis/platform/windows/apps_paths.spec.md",
)

# Models offered before Codex or Claude has ever reported its list. Once a bridge has checked in, the menu
# lists what that runtime reported instead (``_reported_model_choices``). The bridge preflight checks the
# chosen one against the live list, and an unlisted value set by hand is shown as an extra entry.
CODEX_MODEL_CHOICES = [
    ("gpt-6-luna", "GPT-6-Luna"),
    ("gpt-6-sol", "GPT-6-Sol"),
    ("gpt-6.1-sol", "GPT-6.1-Sol"),
    ("gpt-6.1-terra", "GPT-6.1-Terra"),
    ("gpt-6-astra", "GPT-6-Astra"),
    ("gpt-5.6-luna", "GPT-5.6-Luna"),
    ("gpt-5.6-sol", "GPT-5.6-Sol"),
    ("gpt-5.6-terra", "GPT-5.6-Terra"),
]
CLAUDE_MODEL_CHOICES = [
    ("haiku", "Haiku (fastest)"),
    ("sonnet", "Sonnet"),
    ("opus", "Opus"),
    ("claude-fable-5-1[1m]", "Fable"),
    ("default", "Claude Code's choice"),
]


_CLOUD_MODEL_FIELDS = {"claude_model": "claude", "codex_model": "codex",
                       "autopilot_claude_model": "claude", "autopilot_codex_model": "codex"}


def _reported_model_choices(fields: List["FieldMeta"], config_dir: Path) -> List["FieldMeta"]:
    """``fields`` with the Claude and Codex model menus listing what each runtime last reported, named with
    their versions ("Sonnet 5.5"). A mode that never reported keeps its built-in choices."""
    from jarvis.bridge.model_catalog import REPORTED_MODELS_FILE, load_reported_models
    path = config_dir / REPORTED_MODELS_FILE
    result = []
    for fm in fields:
        mode = _CLOUD_MODEL_FIELDS.get(fm.key)
        models = load_reported_models(mode, path) if mode else []
        result.append(replace(fm, choices=[(m.id, m.name) for m in models]) if models else fm)
    return result


def _decimals(step: Optional[float]) -> int:
    """Decimal places a number field shows: as many as its step has (10 shows 45, 0.05 shows 0.25)."""
    if not step:
        return 3
    text = f"{step:.6f}".rstrip("0")
    return len(text.split(".")[1])


def _is_default_value(val: Any, default_val: Any) -> bool:
    """True when ``val`` should be treated as the default and omitted from
    ``config.json`` (the minimal-config invariant).

    A value equal to the default is omitted. An emptied nullable field reads
    back as ``None``; treat that as the default when the default is itself
    empty (``""`` or ``None``) so we never persist a ``null`` for a field
    that would just fall back anyway.
    """
    if val == default_val:
        return True
    return val is None and default_val in (None, "")


def _dictation_hotkey_choices() -> list:
    """Build platform-aware dictation hotkey dropdown choices."""
    from jarvis.dictation.dictation_engine import format_hotkey_display
    from jarvis.config import _default_dictation_hotkey
    default = _default_dictation_hotkey()
    options = [
        ("ctrl+alt", format_hotkey_display("ctrl+alt")),
        ("ctrl+cmd", format_hotkey_display("ctrl+cmd")),
        ("ctrl+shift+d", format_hotkey_display("ctrl+shift+d")),
        ("ctrl+shift", format_hotkey_display("ctrl+shift")),
    ]
    return [
        (val, f"{label} (default)" if val == default else label)
        for val, label in options
    ]


def _on(key: str) -> Callable[[Callable[[str], Any]], bool]:
    """Shown while the switch ``key`` is on."""
    return lambda get: bool(get(key))


def _is(key: str, *values: Any) -> Callable[[Callable[[str], Any]], bool]:
    """Shown while ``key`` holds one of ``values``."""
    return lambda get: get(key) in values


def _all(*conditions: Callable[[Callable[[str], Any]], bool]) -> Callable[[Callable[[str], Any]], bool]:
    return lambda get: all(condition(get) for condition in conditions)


def _embedding_provider(get: Callable[[str], Any]) -> str:
    """The provider embeddings actually use: their own choice, otherwise the chat provider."""
    return get("embedding_provider") or get("llm_provider") or "ollama"


def _build_field_metadata() -> List[FieldMeta]:
    """Build the metadata registry for all user-facing config fields."""
    fields = []
    section = ""

    def heading(title: str) -> None:
        nonlocal section
        section = title

    def f(key, label, desc, cat, ftype, **kw):
        fields.append(FieldMeta(key=key, label=label, description=desc,
                                category=cat, field_type=ftype, section=section, **kw))

    model_choices = [(mid, info["name"]) for mid, info in SUPPORTED_CHAT_MODELS.items()]
    # The tested tool-use models are offered for every role so the tool model can also write replies
    # without a second model loading on each request (reply.spec.md, Tool-Model Mode).
    tool_use_choices = [(mid, info["name"]) for mid, info in TOOL_USE_CHAT_MODELS.items()]
    ollama_chat = _is("llm_provider", "ollama")
    openai_chat = _is("llm_provider", "openai_compatible")
    ollama_embeddings = lambda get: _embedding_provider(get) == "ollama"  # noqa: E731
    openai_embeddings = lambda get: _embedding_provider(get) == "openai_compatible"  # noqa: E731

    heading("Appearance")
    f("appearance", "Appearance", "Choose how Jarvis looks on this computer.", "general", "choice",
      choices=[("light", "Light"), ("dark", "Dark"), ("system", "Match system")])
    heading("Replies")
    f("reply_mode", "Who answers", "Choose a provider to set it up, then select Use to switch.",
      "assistant", "choice", choices=[("local", "Local"), *PROVIDERS.items()])
    heading("Cloud requests")
    f("early_cloud_requests", "Send Voice Requests Early",
      "Let Codex, Claude or your API provider start answering while Jarvis checks a wake-word request. "
      "If you say Stop, keep talking or Jarvis revises the wording, the provider may already have received "
      "the first version. It can use your allowance or cost money. Off by default.",
      "assistant", "bool")
    heading("Personality")
    f("personality", "Style",
      "How Jarvis talks, in every reply mode. Butler is dry and lightly witty, Plain gives the shortest "
      "useful answers with no wit, Friendly is warm and casual, and Custom follows your own description. "
      "Safety, confirmations and honesty stay the same whichever you pick. Switch at any time by saying "
      "\"switch to plain mode\", \"be friendly\" or \"switch to butler mode\".",
      "assistant", "choice",
      choices=[("butler", "Butler"), ("plain", "Plain"),
               ("friendly", "Friendly"), ("custom", "Custom")])
    f("personality_custom_text", "Custom Personality",
      f"Describe how Jarvis should sound, for example \"a calm, encouraging coach who keeps it short\". "
      f"It sets the voice and style only and cannot change Jarvis's rules. Up to {MAX_CUSTOM_CHARS:,} "
      f"characters; empty uses the Butler.",
      "assistant", "text", shown_when=_is("personality", "custom"))
    heading("Quick commands and windows")
    f("fast_commands_enabled", "Quick Commands",
      "Run simple, unambiguous commands such as \"open Word\", \"set volume to 30%\" "
      "or \"what time is it\" instantly, without waiting for the AI model. "
      "Anything unclear still goes to the AI.",
      "computer", "bool")
    f("windows_tools_enabled", "Windows Control Tools",
      "Let Jarvis open and arrange applications and windows, open folders, change the volume, control "
      "media and read system information. Off removes all of them.",
      "computer", "bool")
    f("windows_fancyzones_enabled", "Use FancyZones Layouts",
      "Let window placement use the zone layouts you set up in Microsoft PowerToys FancyZones. "
      "Jarvis only reads them from this computer and never changes them.",
      "computer", "bool")
    heading("Web search")
    f("web_search_enabled", "Web Search",
      "Let Jarvis search the web when it needs current information. Only the search words are sent, "
      "to the search engine.",
      "connections", "bool")
    f("wikipedia_fallback_enabled", "Wikipedia Fallback",
      "Use Wikipedia as a last-resort source when other search engines fail. "
      "No key, no account, privacy-light.",
      "connections", "bool", advanced=True, shown_when=_on("web_search_enabled"))
    f("brave_search_api_key", "Brave Search API Key",
      "Optional. When set, Brave is used as the primary fallback if DuckDuckGo "
      "is blocked. Free tier: 2,000 queries/month at api.search.brave.com. Kept in Windows Credential Manager, never in config.json; only whether one is stored is shown.",
      "connections", "secret", advanced=True, shown_when=_on("web_search_enabled"))
    heading("Performance")
    f("low_power_mode", "Low Power Mode",
      "Use less memory and power: Jarvis skips loading AI models at start-up, and Ollama unloads them a "
      "minute after use instead of keeping them ready. The first reply after a pause is slower.",
      "general", "bool")

    heading("Start-up")
    f("open_logs_on_startup", "Open Logs at Start-up",
      "Open the Logs window when you launch the desktop app. Off by default. "
      "Jarvis collects start-up logs either way, and Help > Logs opens the window.",
      "general", "bool")
    f("ready_sound_enabled", "Ready Sound",
      "Play a quiet chime when Jarvis is ready to listen, even when the orb is hidden.",
      "general", "bool")

    # --- Listening ---
    heading("Microphone")
    f("voice_device", "Microphone",
      "Which microphone Jarvis listens on. System default follows your computer.",
      "voice", "device")
    f("sample_rate", "Sample Rate",
      "How often the microphone is sampled. 16000 Hz is what speech recognition expects; change it only "
      "if your microphone refuses that rate.",
      "voice", "choice", advanced=True,
      choices=[("16000", "16000 Hz"), ("44100", "44100 Hz"), ("48000", "48000 Hz")])
    heading("Wake word")
    f("wake_word", "Wake Word",
      "The word that gets Jarvis's attention. It cannot be left empty.",
      "voice", "str", required=True)
    f("wake_fuzzy_ratio", "Wake Word Strictness",
      "How closely what you say must match the wake word, from 0.5 (loose) to 1.0 (exact). Raise it if "
      "Jarvis wakes by mistake; lower it if it misses you.",
      "voice", "float", min_val=0.5, max_val=1.0, step=0.01)
    f("wake_sound_enabled", "React to the Sound of the Wake Word",
      "Light up as soon as the wake word is heard, before you finish speaking. What you said still "
      "decides whether Jarvis answers. Runs locally on the CPU. Takes effect after Jarvis restarts.",
      "voice", "bool")
    f("wake_sound_threshold", "Wake Sound Sensitivity",
      "Lower reacts more readily but also to sound-alike words, from 0.05 to 0.95. Takes effect after "
      "Jarvis restarts.",
      "voice", "float", min_val=0.05, max_val=0.95, step=0.05, shown_when=_on("wake_sound_enabled"))
    f("voice_wake_wait_seconds", "Wait After Wake Word",
      "How long Jarvis waits for your request when you say only the wake word and pause.",
      "voice", "float", min_val=1.0, max_val=30.0, step=0.5, suffix="s")
    heading("Follow-up listening")
    f("voice_collect_seconds", "Pause Before Sending",
      "How long Jarvis waits after you stop talking before it answers. Raise it if Jarvis cuts you off "
      "mid-sentence.",
      "voice", "float", min_val=0.5, max_val=30.0, step=0.1, suffix="s")
    f("hot_window_enabled", "Follow-up Listening",
      "Keep listening for a few seconds after each reply, so you can carry on without saying the wake "
      "word again.",
      "voice", "bool")
    f("hot_window_seconds", "Follow-up Time",
      "How long Jarvis keeps listening for a follow-up after a reply.",
      "voice", "float", min_val=1.0, max_val=30.0, step=0.5, suffix="s",
      shown_when=_on("hot_window_enabled"))
    heading("Floating orb")
    f("orb_colour", "Orb colour", "Colour of the orb, wake effect, pointer ring and phone orb.",
      "general", "choice", choices=[(name, name.title()) for name in ORB_COLOURS])
    heading("Wake screen effect")
    f("wake_overlay_enabled", "Wake Screen Effect",
      "Fill the edges of every screen with soft light that breathes and pulses while Jarvis is awake, "
      "from the wake word until the conversation ends. Click-through and never takes focus; screens showing a "
      "full-screen app are left alone.",
      "general", "bool")
    heading("Voice recognition")
    f("speaker_verification", "Speaker Verification",
      "Only respond to your own voice. Soft ignores voices that are confidently someone else; "
      "strict needs your voice. Requires an enrolled voice (see below).",
      "voice", "choice",
      choices=[("off", "Off"), ("soft", "Soft: ignore other voices"), ("strict", "Strict: owner only")])
    f("barge_in_enabled", "Talk Over Jarvis",
      "Lower Jarvis's voice as soon as your enrolled voice is heard over it.",
      "voice", "bool", shown_when=_is("speaker_verification", "soft", "strict"))

    # --- Speaking ---
    heading("Jarvis’s voice")
    f("speak_replies_early", "Speak replies early",
      "Start speaking sentences while the local model, ChatGPT or Claude writes the answer. "
      "Turn off to wait for the complete reply. This does not send requests any earlier.",
      "voice", "bool")
    f("tts_enabled", "Speak Replies",
      "Read replies aloud. Off keeps Jarvis silent; replies still appear in the chat.",
      "voice", "bool")
    f("tts_pc_speakers_enabled", "Voice on This PC",
      "Play Jarvis's voice through this computer's speakers or headphones. Turn it off to speak only through "
      "another voice output, such as one added by an extension.",
      "voice", "bool", shown_when=_on("tts_enabled"))
    f("tts_engine", "Voice Engine",
      "Piper is the lightest and fastest on any PC. Kokoro sounds more natural but uses more memory and "
      "starts speaking a little later on PCs without a graphics card; it is best with one. Chatterbox clones "
      "a voice from a recording and needs a strong PC, ideally an NVIDIA graphics card. All run on this computer.",
      "voice", "choice",
      choices=[("piper", "Piper (lightest, default)"), ("kokoro", "Kokoro (more natural)"),
               ("chatterbox", "Chatterbox (voice cloning)")],
      shown_when=_on("tts_enabled"))
    piper = _all(_on("tts_enabled"), _is("tts_engine", "piper"))
    kokoro = _all(_on("tts_enabled"), _is("tts_engine", "kokoro"))
    chatterbox = _all(_on("tts_enabled"), _is("tts_engine", "chatterbox"))
    heading("Piper voice")
    f("tts_piper_voice", "Voice",
      "Which Piper voice speaks. A voice not used before downloads once (about 20 to 120 MB) when you "
      "preview it or when Jarvis starts.",
      "voice", "choice", choices=[(key, v.label) for key, v in piper_voices().items()], shown_when=piper)
    f("tts_piper_length_scale", "Speaking Speed",
      "Below 1.0 speaks faster, above 1.0 slower.",
      "voice", "float", min_val=0.1, max_val=3.0, step=0.05, shown_when=piper)
    f("tts_piper_sentence_silence", "Pause Between Sentences",
      "Silence after each sentence.",
      "voice", "float", min_val=0.0, max_val=2.0, step=0.05, suffix="s", shown_when=piper)
    f("tts_piper_noise_scale", "Expressiveness",
      "Higher varies the tone more; lower sounds flatter and steadier.",
      "voice", "float", min_val=0.0, max_val=2.0, step=0.05, advanced=True, shown_when=piper)
    f("tts_piper_noise_w", "Rhythm Variation",
      "Higher gives a livelier, less even rhythm.",
      "voice", "float", min_val=0.0, max_val=2.0, step=0.05, advanced=True, shown_when=piper)
    f("tts_piper_model_path", "Custom Voice File",
      "Full path to a Piper .onnx voice of your own. Leave empty to use the voice chosen above.",
      "voice", "str", nullable=True, advanced=True, shown_when=piper)
    f("tts_piper_speaker", "Speaker Number",
      "For voice files that contain several speakers: which one to use.",
      "voice", "int", min_val=0, max_val=99, nullable=True, advanced=True, shown_when=piper)
    heading("Kokoro voice")
    f("tts_kokoro_voice", "Voice",
      "Which Kokoro voice speaks. Kokoro's files (about 350 MB) download once, the first time you preview or "
      "use it; until then Piper speaks.",
      "voice", "choice", choices=list(KOKORO_VOICES.items()), shown_when=kokoro)
    f("tts_kokoro_speed", "Speaking Speed",
      "1.0 is natural; higher speaks faster, lower slower.",
      "voice", "float", min_val=KOKORO_SPEED_RANGE[0], max_val=KOKORO_SPEED_RANGE[1], step=0.05,
      shown_when=kokoro)
    f("tts_kokoro_device", "Runs On",
      "The graphics card starts speaking sooner; the processor uses no graphics memory. When the graphics "
      "card cannot be used, Kokoro runs on the processor.",
      "voice", "choice", choices=[("gpu", "Graphics card"), ("cpu", "Processor")], shown_when=kokoro)
    heading("Chatterbox voice")
    f("tts_chatterbox_audio_prompt", "Voice to Clone",
      "Full path to a short, clear recording of the voice to copy. Leave empty for Chatterbox's own voice. "
      "Only clone your own voice, or someone's who has given their consent.",
      "voice", "str", nullable=True, shown_when=chatterbox)
    f("tts_chatterbox_exaggeration", "Emotion",
      "How much feeling goes into the voice. 0.5 is natural; higher is more dramatic.",
      "voice", "float", min_val=0.0, max_val=2.0, step=0.05, shown_when=chatterbox)
    f("tts_chatterbox_cfg_weight", "Pacing",
      "How closely speech follows the text and the cloned voice. Lower gives slower, more deliberate "
      "speech; 0.5 suits most voices.",
      "voice", "float", min_val=0.0, max_val=2.0, step=0.05, advanced=True, shown_when=chatterbox)
    f("tts_chatterbox_device", "Runs On",
      "Chatterbox runs best on an NVIDIA graphics card (CUDA). Auto picks the card when there is one.",
      "voice", "choice", choices=[("cuda", "Graphics card (CUDA)"), ("auto", "Auto"), ("cpu", "Processor")],
      advanced=True, shown_when=chatterbox)

    # --- AI Models ---
    heading("Model servers")
    f("llm_provider", "Provider",
      "Where the AI model runs. Ollama is the default. Choose an OpenAI-compatible server for LM Studio, "
      "llama.cpp, vLLM and similar.",
      "advanced", "choice",
      choices=[("ollama", "Ollama (local)"),
               ("openai_compatible", "OpenAI-compatible server")])
    f("ollama_base_url", "Ollama Address",
      "Where Ollama is running. The default is this computer.",
      "advanced", "str", advanced=True, shown_when=lambda get: ollama_chat(get) or ollama_embeddings(get))
    f("llm_base_url", "Server Address",
      "The server's API address, such as http://localhost:1234/v1 for LM Studio.",
      "advanced", "str", nullable=True, shown_when=openai_chat)
    f("llm_api_key", "API Key",
      "Only if the server needs one. Kept in Windows Credential Manager, never in config.json; only whether "
      "one is stored is shown.",
      "advanced", "secret", shown_when=openai_chat)
    heading("Local")
    f("ollama_chat_model", "Chat Model",
      "The model that writes Jarvis's replies.",
      "assistant", "choice", choices=model_choices + tool_use_choices, shown_when=ollama_chat)
    f("llm_chat_model", "Chat Model",
      "The name of the model on the server that writes Jarvis's replies. Leave empty to use the same name "
      "as the Ollama chat model.",
      "assistant", "str", nullable=True, shown_when=openai_chat)
    heading("Model servers")
    f("fast_model", "Fast Model",
      "A small, quick model for real-time work such as deciding whether you spoke to Jarvis and which "
      "tool fits. Automatic picks the right one for your provider.",
      "advanced", "choice", choices=[("", "Automatic (recommended)")] + model_choices + tool_use_choices)
    f("tool_model", "Tool Model",
      "Optional separate model that chooses and calls tools while the chat model writes the reply. "
      "GPT-OSS 20B chose tools best in testing but needs about 13 GB, so the two models take turns in memory "
      "unless both fit on your graphics card. Off lets the chat model do both.",
      "advanced", "choice",
      choices=[("", "Off (chat model uses tools)")] + tool_use_choices + model_choices)
    heading("Local")
    f("llm_thinking_enabled", "Think Before Answering",
      "Let the chat model reason before it replies. Slower, sometimes better answers.",
      "assistant", "bool")
    heading("Time limits")
    f("llm_chat_timeout_sec", "Answer Time Limit",
      "How long to wait for the chat model's reply before giving up.",
      "advanced", "float", min_val=10, max_val=600, step=10, suffix="s")
    heading("Embeddings")
    f("embedding_provider", "Embedding Provider",
      "Embeddings let Jarvis search its memory. They use the chat provider unless you pick another, for "
      "example Ollama when your chat server has no embeddings.",
      "advanced", "choice", advanced=True,
      choices=[("", "Same as chat provider"),
               ("ollama", "Ollama (local)"),
               ("openai_compatible", "OpenAI-compatible server")])
    f("ollama_embed_model", "Embedding Model",
      "The Ollama model used to search memory. Changing it makes older memories harder to find until "
      "they are processed again.",
      "advanced", "str", advanced=True, shown_when=ollama_embeddings)
    f("embedding_model", "Embedding Model",
      "The server's embedding model name. Leave empty to use the same name as the Ollama embedding model.",
      "advanced", "str", nullable=True, shown_when=openai_embeddings)
    f("embedding_base_url", "Embedding Server Address",
      "Only if embeddings come from a different server than chat. Leave empty to use the chat server.",
      "advanced", "str", nullable=True, shown_when=openai_embeddings)
    f("embedding_api_key", "Embedding API Key",
      "Only if the embedding server needs a different key; without one the chat key is used. Kept in Windows Credential Manager, never in config.json; only whether one is stored is shown.",
      "advanced", "secret", shown_when=openai_embeddings)

    for mode, name in PROVIDERS.items():
        heading(name)
        selected = _is("reply_mode", mode)
        recipient = RECIPIENTS[mode]

        def provider(key, label, desc, ftype, **kw):
            f(f"{mode}_{key}", label, desc, "assistant", ftype, shown_when=selected, **kw)

        cost = {"codex": "Uses your ChatGPT sign-in and allowance through Codex.",
                "claude": "Uses your subscription and Claude Code sign-in.",
                "api": "Your provider bills separately."}[mode]
        provider("enabled", f"Allow {name}",
                 f"{recipient[0].upper() + recipient[1:]} receives your requests, allowed context and tool results. {cost}",
                 "bool")
        if mode == "api":
            provider("display_name", "Display name", "The name shown for this connection in chat.", "str")
            provider("base_url", "Base address",
                     "Use HTTPS including any /v1 prefix, without /chat/completions. HTTP works only on loopback. "
                     "Changing the address requires the key again.", "str")
            provider("model", "Model", "The model must support streaming Chat Completions and tools.", "str")
            provider("reasoning_effort", "Effort", "Lower effort can speed up replies.", "choice",
                     choices=[("", "Provider default")] + [(v, v.title()) for v in API_REASONING_EFFORTS])
            provider("key", "API key", "Store a key for this address in Windows Credential Manager.", "secret")
        else:
            provider("model", "Model", "Jarvis checks that your account offers this model.", "choice",
                     choices=CODEX_MODEL_CHOICES if mode == "codex" else CLAUDE_MODEL_CHOICES)
            efforts = [("low", "Low"), ("medium", "Medium"), ("high", "High"),
                       ("xhigh", "Extra high"), ("max", "Maximum")]
            efforts += [("ultra", "Ultra")] if mode == "codex" else [("", "Model default")]
            provider("reasoning_effort" if mode == "codex" else "effort", "Effort", "Lower is faster.",
                     "choice", choices=efforts)
            if mode == "codex":
                provider("service_tier", "Speed", "Fast uses more of your ChatGPT allowance.", "choice",
                         choices=[("", "Standard"), ("priority", "Fast")])
            provider("executable", "Program", f"Use the installed {mode} program or enter its full path.",
                     "str", advanced=True)
        provider("timeout_sec", "Answer time limit", "How long to wait for a reply.",
                 "float", min_val=5, max_val=600, step=5, suffix="s", advanced=True)
        provider("queue_limit", "Queued requests", "Requests allowed to wait behind the current one.",
                 "int", min_val=0, max_val=5, step=1, advanced=True)
        provider("max_tool_calls", "Tool calls per request", "Limit the number of tools used for one answer.",
                 "int", min_val=1, max_val=20, step=1, advanced=True)
        heading("What each provider can see")
        for suffix, (label, detail) in SHARING.items():
            f(f"{mode}_{suffix}", label, f"{name} ({recipient}). {detail}", "privacy", "bool", column=mode)
        f(f"{mode}_recent_dialogue_messages", "Recent messages", f"Maximum messages sent to {recipient}.",
          "privacy", "int", min_val=0, max_val=20, step=1, column=mode)

    # --- Privacy ---
    heading("Screen and files")
    f("screen_awareness_enabled", "Screen Awareness",
      "Let Jarvis look at your screen when you ask about it (\"what's on my screen?\", \"what does this "
      "error mean?\"). It captures the screen only for that request, reads its text on this computer and never "
      "stores it. In a cloud mode the screen you asked about is sent to that model. Turn this off "
      "and Jarvis never looks at the screen. Takes effect after Jarvis restarts.",
      "computer", "bool")
    f("file_delete_enabled", "Allow File Deletion",
      "Let Jarvis delete a file in your home folder when you ask, after you confirm it. Off means Jarvis "
      "cannot delete files at all, whatever is asked and in every reply mode. Moving, copying and "
      "renaming are not affected. Takes effect after Jarvis restarts.",
      "computer", "bool")
    heading("Updates")
    f("update_check_on_startup", "Check for Updates at Start-up",
      "Off by default. When on, the installed app asks GitHub whether a newer version exists each time it "
      "starts. When off, nothing is sent until you choose Help > Check for Updates in the tray menu.",
      "general", "bool")
    heading("Activity log")
    logging = _on("activity_log_enabled")
    f("activity_log_enabled", "Record Activity",
      "Off by default. When on, Jarvis records which application is in the foreground and its window "
      "title (with emails, tokens and similar secrets removed), and when you are idle, so you can ask "
      "what you were working on. It is stored only in Jarvis's database on this computer. It never records "
      "keystrokes, screen contents, file contents, or password managers and private browsing windows. It "
      "can also name files you opened while it was recording, read from Windows' recent items when you "
      "ask. Pause recording from the tray, or delete the history here. Takes effect after Jarvis restarts.",
      "privacy", "bool")
    f("activity_log_paused", "Paused",
      "Stop recording without turning the log off. Also available from the tray.",
      "privacy", "bool", shown_when=logging)
    f("activity_log_retention_days", "Keep History",
      "Days of history to keep. Older sessions are deleted once a day.",
      "privacy", "int", min_val=1, max_val=365, step=1, suffix="days", shown_when=logging)
    f("activity_log_excluded_processes", "Never Record These Applications",
      "Executable names that are never recorded (not even that they were used). Defaults to common "
      "password managers. Replacing this list replaces the defaults.",
      "privacy", "list", shown_when=logging)
    f("activity_log_private_title_markers", "Never Record Windows Containing",
      "Window titles containing any of these words are never recorded. Defaults to the private-browsing "
      "markers of common browsers in many languages.",
      "privacy", "list", shown_when=logging)
    f("activity_log_idle_after_sec", "Idle After",
      "Time without keyboard or mouse input before time is recorded as idle instead of as the "
      "application you left open.",
      "privacy", "float", min_val=30, max_val=3600, step=30, suffix="s", advanced=True, shown_when=logging)
    heading("Document search")
    documents = _on("document_search_enabled")
    f("document_search_enabled", "Search My Documents",
      "Off by default. When on, Jarvis reads the .txt, .md, .pdf and .docx files in the folders below and "
      "builds a search index on this computer with your local embedding model, so you can ask what a document "
      "says (\"what did my lease say about pets?\"). The index is stored only in Jarvis's database on this "
      "PC. Hidden folders and files kept only in the cloud (OneDrive online-only files) are never read. "
      "Indexing runs in the background while Jarvis is idle. Rebuild or delete the index here. "
      "Takes effect after Jarvis restarts.",
      "privacy", "bool")
    f("document_search_folders", "Folders to Index",
      "Folders inside your home folder: Documents, Desktop, a path such as Documents/University, or a full "
      "path. Folders outside your home folder are skipped.",
      "privacy", "list", shown_when=documents)
    f("document_search_max_file_mb", "Largest File",
      "Files bigger than this are not indexed.",
      "privacy", "int", min_val=1, max_val=500, step=1, suffix="MB", advanced=True, shown_when=documents)
    f("document_search_rescan_minutes", "Check for Changes Every",
      "How often the folders are checked for new or changed documents.",
      "privacy", "int", min_val=5, max_val=1440, step=5, suffix="min", advanced=True, shown_when=documents)
    heading("Calendar and email")
    calendar_on = _on("calendar_enabled")
    f("calendar_enabled", "Read My Calendar",
      "Let Jarvis read your calendars when you ask (\"what's on today?\", \"when is my next meeting?\"). Read "
      "only: it never adds or changes events. Connecting a calendar above turns this on. Takes effect after Jarvis "
      "restarts.",
      "connections", "bool")
    f("email_enabled", "Read My Email",
      "Let Jarvis check your inbox when you ask (\"any new emails?\", \"read me the latest email from Sam\"). "
      "Read only: it never sends, deletes or marks anything as read. Connecting a mailbox above turns this on. "
      "Takes effect after Jarvis restarts.",
      "connections", "bool")
    f("calendar_cache_minutes", "Reuse Calendar Link For",
      "Minutes a calendar read from a link is reused before it is downloaded again. When offline, Jarvis answers "
      "from the last copy and says so.",
      "connections", "int", min_val=0, max_val=1440, step=5, suffix="min", advanced=True, shown_when=calendar_on)
    heading("Smart home")
    smart_home = _on("smarthome_enabled")
    f("smarthome_enabled", "Control My Smart Home",
      "Let Jarvis control lights, plugs, fans, blinds, thermostats, locks and sensors through your own Home "
      "Assistant or MQTT broker on your home network (\"turn off the kitchen lights\"). Jarvis never contacts a "
      "device maker. It always asks before unlocking, disarming, opening a garage door or gate, running a script "
      "or changing more than 10 devices. Restart Jarvis after changing it.",
      "connections", "bool")
    heading("Home Assistant")
    f("smarthome_ha_url", "Home Assistant Address",
      "Your Home Assistant's address on your home network, such as http://192.168.1.50:8123 or "
      "http://homeassistant.local:8123. Only home-network addresses and this computer are accepted. Paste an access "
      "token below and press Test connection before saving.",
      "connections", "str", nullable=True, shown_when=smart_home)
    f("smarthome_ha_verify_tls", "Check Home Assistant's Certificate",
      "For an https:// address. Leave on unless your Home Assistant uses its own self-signed certificate, which "
      "Jarvis can only accept with checking turned off.",
      "connections", "bool", advanced=True, shown_when=smart_home)
    heading("MQTT")
    f("smarthome_mqtt_host", "MQTT Broker Address",
      "Your MQTT broker's address on your home network, for devices that announce themselves in Home Assistant's "
      "MQTT discovery format (ESPHome, Tasmota, WLED, Zigbee2MQTT). Leave empty if you use only Home Assistant.",
      "connections", "str", nullable=True, shown_when=smart_home)
    f("smarthome_mqtt_port", "MQTT Broker Port",
      "Usually 1883, or 8883 with TLS.",
      "connections", "int", min_val=1024, max_val=65535, step=1, shown_when=smart_home)
    f("smarthome_mqtt_username", "MQTT User Name",
      "Leave empty if the broker needs no login. The password goes in the box below.",
      "connections", "str", nullable=True, shown_when=smart_home)
    f("smarthome_mqtt_tls", "Use TLS",
      "Encrypt the connection to the broker.",
      "connections", "bool", shown_when=smart_home)
    f("smarthome_mqtt_discovery_prefix", "Discovery Prefix",
      "The topic devices announce themselves under. Home Assistant's default is homeassistant.",
      "connections", "str", advanced=True, shown_when=smart_home)
    heading("Location")
    located = _on("location_enabled")
    f("location_enabled", "Use Location",
      "Let Jarvis use your approximate location for weather, local time and nearby answers. It is worked "
      "out on this computer from your internet address, using the GeoLite2 location database you add in Setup.",
      "privacy", "bool")
    f("location_auto_detect", "Detect Automatically",
      "Work out your location from this computer's internet address. Off uses only the address entered below.",
      "privacy", "bool", shown_when=located)
    f("location_ip_address", "Internet Address to Use",
      "An internet (IP) address to locate instead of this computer's. Leave empty to use this computer's address while "
      "Detect Automatically is on.",
      "privacy", "str", nullable=True, shown_when=located)
    f("location_cache_minutes", "Recheck Location Every",
      "How long a detected location is reused before it is worked out again.",
      "privacy", "int", min_val=1, max_val=1440, step=5, suffix="min", advanced=True, shown_when=located)
    f("location_cgnat_resolve_public_ip", "Look Up Public Address",
      "Some internet providers share one address among many homes, which hides your real one. When on, "
      "Jarvis asks a public service for your address so the location is right.",
      "privacy", "bool", advanced=True, shown_when=located)

    # --- Memory & Dictation ---
    heading("Memory")
    f("dialogue_memory_timeout", "Conversation Ends After",
      "Idle time after which a conversation is written to the diary and Jarvis forgets what \"it\" and "
      "\"that\" referred to.",
      "privacy", "float", min_val=30, max_val=3600, step=30, suffix="s")
    f("memory_enrichment_max_results", "Memories per Reply",
      "How many past memories are added to each reply.",
      "privacy", "int", min_val=1, max_val=50)
    f("memory_enrichment_source", "Where Memories Come From",
      "The diary holds summaries of past conversations; the memory graph holds facts sorted by topic.",
      "privacy", "choice", advanced=True,
      choices=[("diary", "Diary only"), ("graph", "Memory graph only"), ("all", "Both")])
    heading("Dictation")
    dictating = _on("dictation_enabled")
    f("dictation_enabled", "Dictation",
      "Hold a hotkey to record speech, release to paste what you said into any app.",
      "voice", "bool")
    f("dictation_hotkey", "Dictation Hotkey",
      "Key combination to hold for dictation. Double-tap it for hands-free dictation.",
      "voice", "choice", choices=_dictation_hotkey_choices(), shown_when=dictating)
    f("dictation_custom_dictionary", "Custom Words",
      "Corrections applied to dictation, one per line as 'wrong -> right' (e.g. 'Jarvice -> Jarvis').",
      "voice", "list", shown_when=dictating)
    f("dictation_filler_removal", "Remove Filler Words",
      "Use the local AI model to remove filler words (um, uh, like) from dictation.",
      "voice", "bool", shown_when=dictating)
    f("dictation_thinking_enabled", "Think While Cleaning Up",
      "Let the model reason while removing filler words. Better results, slower paste.",
      "voice", "bool", shown_when=_all(dictating, _on("dictation_filler_removal")))

    # --- Extras ---
    heading("Phone access")
    phone = _on("remote_access_enabled")
    f("remote_access_enabled", "Allow Phone Access",
      "Reach Jarvis from your phone: the orb, the conversation and desktop confirmations in your phone's "
      "browser. Jarvis serves the page itself on this computer and answers only phones you pair, on your home "
      "network or your own VPN (such as Tailscale). Pair a phone from the tray: Phone Access. "
      "Restart Jarvis after changing it.",
      "connections", "bool")
    f("remote_access_allow_confirm", "Approve From the Phone",
      "Let a paired phone approve or deny actions that ask for confirmation on the desktop, such as "
      "deleting a file. Off keeps those answers on this computer.",
      "connections", "bool", shown_when=phone)
    f("remote_access_quick_actions", "Quick Actions",
      "Commands shown as one-tap buttons on the phone, one per line. Each is sent as if typed.",
      "connections", "list", shown_when=phone)
    f("remote_access_tls_cert", "HTTPS Certificate File",
      "Needed for talking to Jarvis from the phone (browsers allow the microphone only over HTTPS). "
      "Leave the three HTTPS settings to a command: python -m jarvis.remote cert --local makes a "
      "certificate on this computer for phones on your home network, and python -m jarvis.remote cert gets one "
      "from your local Tailscale. Both fill them in.",
      "connections", "str", advanced=True, shown_when=phone)
    f("remote_access_tls_key", "HTTPS Key File",
      "The private key of the certificate above. Keep it on this computer.",
      "connections", "str", advanced=True, shown_when=phone)
    f("remote_access_tls_host", "HTTPS Address",
      "The certificate's name, such as pc.tail1234.ts.net. The phone opens https://<this name>:8765/.",
      "connections", "str", advanced=True, shown_when=phone)
    f("remote_access_host", "Listen Address",
      "0.0.0.0 listens on every network of this computer; only private addresses are ever answered. Enter one "
      "address, such as this computer's Tailscale address, to answer on that network only.",
      "connections", "str", advanced=True, shown_when=phone)
    f("remote_access_port", "Phone Port",
      "The port the phone connects to, as in http://<this computer>:8765/.",
      "connections", "int", min_val=1024, max_val=65535, step=1, advanced=True, shown_when=phone)
    heading("Home Assistant voice")
    link = _on("voice_link_enabled")
    f("voice_link_enabled", "Answer Home Assistant Speakers",
      "Let Home Assistant's voice speakers, such as an Echo, use Jarvis to listen, answer and talk. Only a Home "
      "Assistant you pair can connect, over your home network or your own VPN (such as Tailscale). Anyone near the "
      "speaker can talk to it, so it can chat, search the web, tell the time and weather, calculate and control "
      "lights, and nothing else: no files, email, calendar, memories or control of this computer. Pair with "
      "python -m jarvis.voice_link pair. Restart Jarvis after changing it.",
      "connections", "bool")
    f("voice_link_voice", "Speaker Voice",
      "The voice the speaker answers in. Always a voice on this computer, whatever voice Jarvis uses here. A Kokoro or "
      "Piper voice must already be downloaded.",
      "connections", "choice", choices=voice_link_choices(), shown_when=link)
    f("voice_link_location", "Speaker Location",
      "The town the speaker is in, such as Leeds, UK, for its weather. Left blank, it asks which town.",
      "connections", "str", shown_when=link)
    f("voice_link_host", "Speaker Listen Address",
      "0.0.0.0 listens on every network of this computer; only private addresses are ever answered. Enter this computer's "
      "Tailscale address to answer on Tailscale only.",
      "connections", "str", advanced=True, shown_when=link)
    f("voice_link_port", "Speaker Port",
      "The port Home Assistant connects to.",
      "connections", "int", min_val=1024, max_val=65535, step=1, advanced=True, shown_when=link)
    heading("Web chat")
    f("web_chat_port", "Web chat port",
      "The local port the page is served on (127.0.0.1 only).",
      "general", "int", min_val=1024, max_val=65535, step=1, advanced=True)
    heading("TV")
    f("roku_host", "Roku TV Address",
      "The Roku TV's address on your home network, such as 192.168.1.50, to control it by voice. Empty turns TV "
      "control off. Only private home-network addresses are accepted. Reserve the address for the TV in your "
      "router so it does not change, and turn on Settings > System > Advanced system settings > Control by "
      "mobile apps > Network access (Default or Permissive) on the TV. To find the address, run "
      "python -m jarvis.devices.roku --discover. Restart Jarvis after changing it.",
      "connections", "str", nullable=True)
    heading("Apple Music")
    f("apple_music_enabled", "Allow Apple Music",
      "Play songs, albums, artists and your own playlists in the Apple Music app by voice, such as \"play "
      "Bohemian Rhapsody\". Jarvis opens the item in the app and presses Play for you. To find songs, albums "
      "and artists, the words you ask for are sent to Apple's public iTunes Search service (no account or "
      "key); your own playlists are found in the app without sending anything. Needs the Apple Music app "
      "from the Microsoft Store and an internet connection. Restart Jarvis after changing it.",
      "connections", "bool")
    f("apple_music_country", "Apple Music Store Country",
      "Two-letter country of your Apple Music store, such as GB, used for searches. Empty uses the Windows "
      "region.",
      "connections", "str", nullable=True, advanced=True, shown_when=_on("apple_music_enabled"))
    heading("Autopilot")
    autopilot = _on("autopilot_enabled")
    f("autopilot_enabled", "Allow Autopilot",
      "Jarvis shows you what to press in the window in front (Guide) or does it for you (Control). "
      "This only makes it available: say \"start autopilot\" or \"take control\", or use the "
      "hotkey or the tray. Say \"stop\", press Esc twice or click Stop to end it. A coloured frame shows while it is "
      "on. Unless you have enrolled your voice, anyone in the room can ask Guide things without saying Jarvis's name; "
      "Control then needs the name. Takes effect after Jarvis restarts.",
      "computer", "bool")
    f("autopilot_brain", "Model Used", "Who looks at the screen and decides. Only the local model keeps your screen on "
      "this PC.", "computer", "choice", shown_when=autopilot,
      choices=[("follow", "Whoever answers me"), ("local", "Local"), *PROVIDERS.items()])

    def brain_is(which):
        return lambda get: bool(get("autopilot_enabled")) and which == (
            get("reply_mode") if get("autopilot_brain") in (None, "", "follow") else get("autopilot_brain"))

    f("autopilot_share_with_cloud", "Let a Cloud Model See Your Screen",
      "While Autopilot is on, the controls, text and pictures of the window in front go to the chosen provider after "
      "every step. Control also shares open app names and redacted titles that share a word with your request.", "computer", "bool",
      shown_when=lambda get: bool(get("autopilot_enabled")) and not brain_is("local")(get))
    f("autopilot_local_model", "Local Model", "An installed model for Autopilot alone, best one that can see pictures. "
      "Empty uses the chat model.", "computer", "str", shown_when=brain_is("local"))
    speeds = [("low", "Low"), ("medium", "Medium"), ("high", "High"), ("xhigh", "Extra high"), ("max", "Maximum")]
    f("autopilot_codex_model", "ChatGPT Model", "The model for Autopilot alone; replies keep their own.",
      "computer", "choice", choices=CODEX_MODEL_CHOICES, shown_when=brain_is("codex"))
    f("autopilot_codex_effort", "ChatGPT Effort", "Lower is faster. Raise it when Control makes mistakes.",
      "computer", "choice", choices=speeds, shown_when=brain_is("codex"))
    f("autopilot_codex_fast", "ChatGPT Fast Mode", "Quicker steps that use more of your ChatGPT allowance.",
      "computer", "bool", shown_when=brain_is("codex"))
    f("autopilot_claude_model", "Claude Model", "The model for Autopilot alone; replies keep their own.",
      "computer", "choice", choices=CLAUDE_MODEL_CHOICES, shown_when=brain_is("claude"))
    f("autopilot_claude_effort", "Claude Effort", "Lower is faster. Raise it when Control makes mistakes.",
      "computer", "choice", choices=speeds + [("", "Model default")], shown_when=brain_is("claude"))
    f("autopilot_input_enabled", "Use the Real Mouse and Keyboard",
      "Control tries Windows controls first and returns the pointer unless you move it. Your input pauses it. "
      "Without this it can still arrange windows, open apps and sites, and use accessible controls. Sending, buying "
      "and deleting still need approval.", "computer", "bool", shown_when=autopilot)
    f("autopilot_resume_ms", "Go On After Your Input",
      "How long Control waits after you last used the mouse or keyboard.",
      "computer", "int", min_val=300, max_val=10000, suffix="ms", advanced=True, shown_when=autopilot)
    f("autopilot_hotkey", "Hotkey", "Starts Autopilot or ends it, for example ctrl+alt+g. Empty for none.",
      "computer", "str", shown_when=autopilot)
    f("autopilot_hotkey_level", "Hotkey Starts", "What the hotkey turns on.", "computer", "choice",
      choices=[("guide", "Guide"), ("control", "Control")],
      shown_when=lambda get: bool(get("autopilot_enabled")) and bool(get("autopilot_hotkey")))
    f("autopilot_excluded_apps", "Never Look At",
      "Applications Autopilot never reads, by process name (for example KeePassXC). One that covers part of another "
      "window is blacked out.", "computer", "list", shown_when=autopilot)
    f("autopilot_idle_minutes", "End When Idle", "Autopilot ends after this long without a request or a new step.",
      "computer", "int", min_val=1, max_val=120, suffix="min", shown_when=autopilot)
    f("autopilot_max_steps", "Steps per Request",
      "How many times Jarvis looks and decides for one request before it stops and asks.",
      "computer", "int", min_val=1, max_val=200, advanced=True, shown_when=autopilot)
    f("autopilot_diagnostics", "Keep Autopilot Logs",
      "Keeps requests (including unfinished speech), window titles, control names, decisions, approvals and replies "
      "on this PC only. Logs may contain personal details. When logging starts, Jarvis deletes logs older than "
      "14 days and keeps up to 50 MB, newest first. Changing this ends the session.", "computer", "bool")
    heading("Gesture control")
    gestures = _on("gesture_snap_enabled")
    f("gesture_snap_enabled", "Allow Gesture Control",
      "Move and scroll windows with your hand through the webcam, palm towards the camera: raise one "
      "finger to aim the pointer, make a fist to grab the window under it and move it, then raise a finger or open "
      "your hand to snap it into the FancyZones zone under the pointer. Raise two fingers and move your hand up or "
      "down to scroll. Open your hand flat to pause, or hold it up for a second to talk to Jarvis. Pull two open "
      "hands apart or together to zoom, and cross your wrists to turn it off. Gestures never click; say \"click\", "
      "\"double click\" or \"right click\" to click at the pointer. This only makes it available: say \"start "
      "gesture control\" to turn the camera on and \"stop gesture control\" to turn it off. Everything stays on "
      "this computer. Takes effect after Jarvis restarts.",
      "computer", "bool")
    f("gesture_snap_camera", "Camera",
      "Which webcam to use: 0 is the first one. Run python -m jarvis.gestures --camera N --preview to try one.",
      "computer", "int", min_val=0, max_val=16, shown_when=gestures)
    f("gesture_snap_hand", "Hand",
      "Which hand aims. Any: whichever hand is in view, and the one already in use keeps control.",
      "computer", "choice", choices=[("any", "Any hand"), ("right", "Right hand"), ("left", "Left hand")],
      shown_when=gestures)
    f("gesture_snap_talk", "Raise Hand to Talk",
      "Hold an open hand up for a second while gesture control is on and Jarvis starts listening, as clicking the "
      "orb does. Snapping a window by opening your hand never starts it.",
      "computer", "bool", shown_when=gestures)
    f("gesture_snap_two_hands", "Two-Hand Gestures",
      "Pull two open hands apart or together to zoom the window under the pointer, and cross your wrists to turn "
      "gesture control off. Tracking two hands takes a little more processing.",
      "computer", "bool", shown_when=gestures)
    f("gesture_snap_pointer_ring", "Pointer Ring",
      "Show a small glowing ring round the mouse pointer while gesture control is on, so the pointer is easy to "
      "follow. Clicks pass through it and it never takes focus. Applies as soon as Settings are saved.",
      "computer", "bool", shown_when=gestures)
    f("gesture_snap_comfort_box", "Reach",
      "How much of the camera's view stands for your whole desktop (all monitors), as a share of its width, "
      "centred where you raise your hand. Smaller means less arm movement but a more sensitive pointer.",
      "computer", "float", min_val=0.15, max_val=1.0, step=0.05, shown_when=gestures)
    f("gesture_snap_scroll_speed", "Scroll Speed",
      "How fast two-finger scrolling goes the further your hand moves from where the scroll started.",
      "computer", "float", min_val=0.5, max_val=60.0, step=0.5, shown_when=gestures)
    f("gesture_snap_finger_up", "Finger Raise Point",
      "How straight a finger must be to count as raised. A straight finger reads about 1.3; lower counts a "
      "finger as raised sooner.",
      "computer", "float", min_val=0.8, max_val=2.0, step=0.01, advanced=True, shown_when=gestures)
    f("gesture_snap_finger_down", "Finger Curl Point",
      "How curled a finger must be to count as lowered. A curled finger reads about 0.7. Must be below the "
      "raise point; between the two a finger keeps its last state, so it never flickers.",
      "computer", "float", min_val=0.5, max_val=1.5, step=0.01, advanced=True, shown_when=gestures)
    f("gesture_snap_debounce_ms", "Hold Before It Counts",
      "How long a gesture (one finger, two fingers, a fist or an open hand) must hold to count, so brief "
      "tracking glitches never grab, drop or scroll.",
      "computer", "int", min_val=0, max_val=500, step=10, suffix="ms", advanced=True, shown_when=gestures)
    f("gesture_snap_smoothing", "Pointer Steadiness",
      "How much the pointer is smoothed while your hand is still. Lower is steadier but feels slower.",
      "computer", "float", min_val=0.05, max_val=10.0, step=0.05, suffix="Hz", advanced=True, shown_when=gestures)
    f("gesture_snap_speed_response", "Fast-Move Response",
      "How quickly smoothing gives way when you move fast. Higher keeps up with quick movements better but "
      "lets more shake through.",
      "computer", "float", min_val=0.0, max_val=0.1, step=0.001, advanced=True, shown_when=gestures)

    # --- Advanced (every field here is advanced) ---
    def adv(key, label, desc, ftype, **kw):
        f(key, label, desc, "advanced", ftype, advanced=True, **kw)

    heading("Speech recognition")
    adv("whisper_model", "Recognition Model",
        "Bigger models understand more accurately but are slower and use more memory.",
        "choice", choices=[("tiny", "Tiny"), ("base", "Base"), ("small", "Small"),
                           ("medium", "Medium"), ("large-v3", "Large v3"),
                           ("large-v3-turbo", "Large v3 Turbo")])
    adv("whisper_language", "Spoken Language",
        "Leave blank to detect each command’s language, or enter a Whisper language code such as en.",
        "str")
    adv("whisper_hints_enabled", "Use Word Hints",
        "Help Faster Whisper recognise your wake word, app aliases, workspaces and smart home devices.",
        "bool")
    adv("whisper_hint_words", "Extra Word Hints",
        "Add one name or phrase per entry for Faster Whisper to recognise in commands.",
        "list", shown_when=_on("whisper_hints_enabled"))
    # MLX runs only on Apple Silicon; a value set by hand elsewhere still shows (see the choice widget).
    whisper_backend_choices = [("auto", "Auto")]
    if sys.platform == "darwin":
        whisper_backend_choices.append(("mlx", "MLX (Apple Silicon)"))
    whisper_backend_choices.append(("faster-whisper", "Faster Whisper"))
    adv("whisper_backend", "Recognition Engine",
        "Auto picks the right engine for this computer.",
        "choice", choices=whisper_backend_choices)
    adv("whisper_device", "Recognition Runs On",
        "Auto uses an NVIDIA graphics card (CUDA) when there is one, otherwise the processor.",
        "choice", choices=[("auto", "Auto"), ("cuda", "Graphics card (CUDA)"), ("cpu", "Processor")])
    adv("whisper_compute_type", "Recognition Precision",
        "INT8 is fastest and lightest; Float16 and Float32 are slightly more accurate and need more memory.",
        "choice", choices=[("int8", "INT8 (fastest)"), ("float16", "Float16"), ("float32", "Float32")])
    adv("whisper_min_confidence", "Minimum Confidence",
        "Words recognised with less confidence than this are dropped, which stops made-up text from "
        "background noise.",
        "float", min_val=0.0, max_val=1.0, step=0.05)
    adv("whisper_no_speech_threshold", "Silence Filter",
        "Text recognised from audio that is probably silence is dropped when that chance is at or above this "
        "value. Lower drops more.",
        "float", min_val=0.0, max_val=1.0, step=0.05)
    adv("speech_detector", "Speech Detector",
        "Automatic uses the included Silero model offline. Silero downloads a verified 2.2 MB model once. "
        "WebRTC takes over if either model is unavailable. Restart to apply.",
        "choice", choices=[("auto", "Automatic"), ("webrtc", "WebRTC"), ("silero", "Silero")], shown_when=_on("vad_enabled"))
    heading("When Jarvis stops listening")
    adv("vad_enabled", "Speech Detection",
        "Separate speech from silence and background noise before recognising it.",
        "bool")
    adv("vad_aggressiveness", "Noise Filtering",
        "How strictly WebRTC filters background noise, from 0 (least) to 3 (most).",
        "int", min_val=0, max_val=3, shown_when=_on("vad_enabled"))
    adv("voice_min_energy", "Minimum Speech Loudness",
        "Used only while Speech Detection is off, or if it fails: sounds quieter than this are ignored.",
        "float", min_val=0.0, max_val=1.0, step=0.005)
    adv("endpoint_silence_ms", "Silence That Ends a Phrase",
        "How much silence ends one phrase of speech.",
        "int", min_val=100, max_val=5000, step=50, suffix="ms")
    adv("max_utterance_ms", "Longest Phrase",
        "A single phrase is cut off after this long.",
        "int", min_val=1000, max_val=60000, step=1000, suffix="ms")
    adv("tts_max_utterance_ms", "Longest Phrase While Speaking",
        "A shorter cut-off while Jarvis is talking, so \"stop\" is heard quickly.",
        "int", min_val=500, max_val=10000, step=500, suffix="ms")
    adv("voice_max_collect_seconds", "Longest Request",
        "The most speech collected for one request.",
        "float", min_val=10.0, max_val=600.0, step=10, suffix="s")
    adv("transcript_buffer_duration_sec", "Recent Speech Kept",
        "How much recent speech the wake check can look back over.",
        "float", min_val=10, max_val=600, step=10, suffix="s")
    heading("Echo detection")
    adv("echo_tolerance", "Echo Timing Tolerance",
        "How far out of step with Jarvis's voice a sound can be and still count as its echo. Follow-up "
        "listening also starts this long after a reply.",
        "float", min_val=0.0, max_val=2.0, step=0.05, suffix="s")
    adv("tts_rate", "Estimated Speaking Rate",
        "Roughly how many words a minute Jarvis speaks. It does not change the voice's speed (that is "
        "Speaking Speed); echo detection uses it to tell which words Jarvis was saying.",
        "int", min_val=80, max_val=400, step=10, suffix="WPM", nullable=True)
    heading("Wake check")
    adv("intent_judge_thinking_enabled", "Think During Wake Check",
        "Let the quick \"was that meant for me?\" check reason first. More accurate, slower to respond.",
        "bool")
    adv("intent_judge_timeout_sec", "Wake Check Time Limit",
        "How long the wake check may take.",
        "float", min_val=1, max_val=30, step=0.5, suffix="s")
    heading("Time limits")
    adv("llm_routing_timeout_sec", "Routing Time Limit",
        "How long quick model calls may take: choosing tools, picking memory search words, and warming "
        "each model up at start-up.",
        "float", min_val=1, max_val=600, step=1, suffix="s")
    adv("llm_tools_timeout_sec", "Time and Weather Time Limit",
        "How long the weather tool waits for the model to find the place in your request, and the time "
        "tool waits for its place look-up.",
        "float", min_val=10, max_val=600, step=10, suffix="s")
    adv("llm_embedding_timeout_sec", "Memory Search Time Limit",
        "How long a memory search (embedding) may take.",
        "float", min_val=5, max_val=300, step=5, suffix="s")
    heading("Local model")
    adv("llm_num_ctx", "Context Size",
        "How much text Ollama can consider at once. Larger remembers more of the conversation but uses more "
        "memory.",
        "int", min_val=512, max_val=262144, step=1024, shown_when=ollama_chat)
    adv("llm_keep_alive", "Keep Model Loaded For",
        "How long Ollama keeps a model loaded after a request: a duration such as 30m or 2h, or -1 to keep "
        "it loaded. Longer avoids reload delays and holds memory. Low Power Mode uses 1m.",
        "str", shown_when=ollama_chat)
    heading("Tool use")
    adv("planner_enabled", "Plan Multi-Step Requests",
        "Break requests with several parts into steps before acting on them.",
        "bool")
    adv("tool_selection_strategy", "How Tools Are Chosen",
        "How Jarvis narrows its tools down for each request. The model choosing is the most accurate.",
        "choice", choices=[("llm", "The model chooses"), ("embedding", "By meaning"),
                           ("keyword", "By keyword"), ("all", "Offer every tool")])
    adv("agentic_max_turns", "Most Steps per Request",
        "How many tool steps Jarvis may take before it must answer.",
        "int", min_val=1, max_val=30)
    adv("tool_carryover_max_turns", "Tool Results Remembered",
        "How many earlier replies' tool results stay available for follow-up questions.",
        "int", min_val=0, max_val=10)
    adv("tool_carryover_per_entry_chars", "Tool Result Length Remembered",
        "How many characters of each remembered tool result are kept.",
        "int", min_val=200, max_val=8000, step=100)

    order = ["Appearance", "Start-up", "Updates", "Web chat", "Wake screen effect", "Performance",
             "Replies", "Local", *PROVIDERS.values(), "Personality", "Cloud requests",
             "What each provider can see", "Memory", "Activity log", "Document search", "Location",
             "Calendar and email", "Smart home", "Home Assistant", "MQTT", "TV", "Apple Music",
             "Web search", "Phone access", "Home Assistant voice", "Speech recognition",
             "When Jarvis stops listening", "Model servers", "Embeddings", "Local model", "Time limits"]
    pages = dict(CATEGORIES)
    def position(fm):
        return (list(pages).index(fm.category), order.index(fm.section) if fm.section in order else len(order))
    return sorted(fields, key=position)


FIELD_METADATA = _build_field_metadata()


def _extension_settings(config: Dict[str, Any]) -> tuple[List[FieldMeta], List[tuple[str, str]], Dict[str, Any]]:
    """Fields, pages and defaults of the enabled extensions (``extensions/extensions.spec.md``, Settings)."""
    try:
        from types import SimpleNamespace
        from jarvis.extensions import load_extensions

        enabled = config.get("extensions_enabled")
        folder = config.get("extensions_dir")
        # register() sees every config.json value (with defaults) as an attribute of api.config.
        cfg = SimpleNamespace(**{key: value for key, value in config.items() if key.isidentifier()})
        cfg.extensions_enabled = [n for n in enabled if isinstance(n, str)] if isinstance(enabled, list) else []
        cfg.extensions_dir = folder if isinstance(folder, str) else ""
        loaded = load_extensions(cfg, raw=config, quiet=True)
    except Exception as e:
        debug_log(f"extension settings unavailable: {type(e).__name__}", "settings")
        return [], [], {}
    fields: List[FieldMeta] = []
    pages: List[tuple[str, str]] = []
    for page in loaded.settings_pages():
        category = f"extension:{page.extension}"
        pages.append((category, page.label))
        for item in page.fields:
            fields.append(FieldMeta(key=item.key, label=item.label, description=item.description,
                                    category=category, field_type=item.type,
                                    choices=list(item.choices) if item.choices else None,
                                    min_val=item.min, max_val=item.max, step=item.step, suffix=item.suffix,
                                    nullable=item.nullable))
    # A key is shown once: a built-in field wins, then the first extension that declared it.
    known = {fm.key for fm in FIELD_METADATA}
    unique = []
    for fm in fields:
        if fm.key not in known:
            known.add(fm.key)
            unique.append(fm)
    fields = unique
    return fields, pages, loaded.setting_defaults()


# ---------------------------------------------------------------------------
# Windows Control status (read-only information shown beside the toggles)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WindowsCapability:
    """A group of Windows-control abilities and whether it is usable."""
    label: str
    available: bool


# One label per capability group, matching the tools registered by
# ``jarvis.tools.registry.configure_windows_tools``.
_WINDOWS_CAPABILITY_GROUPS = [
    "Applications and windows",
    "Volume and media",
    "System information",
    "Files and folders",
]

SAFETY_SUMMARY_LINES = [
    "Routine actions (opening apps, volume, media, system info) run directly.",
    "Destructive actions may ask for a spoken yes or no first.",
    "Higher-risk actions need a confirmation on the desktop; voice alone cannot approve them.",
]


def windows_capabilities(windows_tools_enabled: bool,
                         platform: Optional[str] = None) -> List[WindowsCapability]:
    """Which Windows-control groups are usable for the given settings."""
    usable = bool(windows_tools_enabled) and (platform or sys.platform) == "win32"
    return [WindowsCapability(label, usable) for label in _WINDOWS_CAPABILITY_GROUPS]


def windows_status_lines(fast_commands_enabled: bool, windows_tools_enabled: bool,
                         platform: Optional[str] = None) -> List[str]:
    """Plain-text status rows for the Windows Control page."""
    lines = [f"Quick commands: {'On' if fast_commands_enabled else 'Off'}"]
    caps = windows_capabilities(windows_tools_enabled, platform)
    if not caps[0].available:
        reason = ("Windows only" if (platform or sys.platform) != "win32"
                  else "turned off above")
        lines.append(f"Windows control unavailable ({reason})")
    for cap in caps:
        lines.append(f"  {cap.label}: {'Available' if cap.available else 'Unavailable'}")
    return lines


# ---------------------------------------------------------------------------
# Audio device enumeration
# ---------------------------------------------------------------------------

def get_input_devices() -> List[tuple[str, str]]:
    """Return list of (value, display_name) for available audio input devices.

    Returns [("", "System Default")] if sounddevice is not available.
    """
    devices: List[tuple[str, str]] = [("", "System Default")]
    try:
        import sounddevice as sd
        from jarvis.utils.audio_lock import portaudio_lock
        with portaudio_lock:
            listed = sd.query_devices()
        for idx, dev in enumerate(listed):
            try:
                max_in = int(dev.get("max_input_channels", 0))
            except Exception:
                max_in = 0
            if max_in > 0:
                name = dev.get("name", f"Device {idx}")
                devices.append((str(idx), name))
    except Exception as e:
        debug_log(f"could not enumerate audio devices: {e}", "settings")
    return devices


def _saved_device_label(saved: str, devices) -> str:
    """Name a saved microphone that is not listed by number, matching names as the listener does."""
    wanted = saved.lower()
    if wanted in ("default", "system"):
        return "System Default"
    if not saved.isdigit():
        for value, name in devices:
            if value.isdigit() and wanted in name.lower():
                return name
    return f"{saved} (unavailable)"


class _InputDevicesWorker(KeepAliveWorker):
    """Enumerate microphones off the GUI thread so opening Settings never stalls."""

    devices_ready = pyqtSignal(list)

    def run(self) -> None:
        self.devices_ready.emit(get_input_devices())


# ---------------------------------------------------------------------------
# Widget builders
# ---------------------------------------------------------------------------

def validate_field(fm, value):
    from ipaddress import ip_address
    from urllib.parse import urlsplit

    if fm.required and not value:
        return f"{fm.label} cannot be empty."
    if not value:
        return ""
    if fm.key == "api_base_url" and not api_connection.base_address(value):
        return "Use an HTTPS address without credentials, query or fragment. HTTP is allowed only on loopback."
    if fm.key in ("ollama_base_url", "llm_base_url", "embedding_base_url"):
        try:
            address = urlsplit(value)
            if address.scheme not in ("http", "https") or not address.hostname or address.port == 0 or address.username:
                return "Enter a server address beginning with http:// or https://, without credentials."
        except ValueError:
            return "Enter a valid server address and port."
    if fm.key == "personality_custom_text" and len(value) > MAX_CUSTOM_CHARS:
        return f"Use at most {MAX_CUSTOM_CHARS:,} characters."
    if fm.key == "apple_music_country" and not re.fullmatch("[A-Za-z]{2}", value):
        return "Enter a two-letter country code."
    if fm.key in ("location_ip_address", "roku_host", "remote_access_host", "voice_link_host"):
        try:
            addr = ip_address(value)
        except ValueError:
            return "Enter a valid IP address."
        if fm.key == "roku_host" and not addr.is_private:
            return "Enter the private address of your TV on the home network."
    return ""


class Switch(QCheckBox):
    """A keyboard-operable checkbox with a position cue as well as colour."""
    def sizeHint(self):
        return QSize(44, 30)

    def minimumSizeHint(self):
        return self.sizeHint()

    def hitButton(self, point):
        return self.rect().contains(point)

    def paintEvent(self, event):
        from desktop_app.themes import HUD_COLORS
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate((self.width() - 44) / 2, (self.height() - 30) / 2)
        if not self.isEnabled():
            painter.setOpacity(.55)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(HUD_COLORS["switch_on" if self.isChecked() else "switch_off"]))
        painter.drawRoundedRect(QRectF(5, 5, 34, 20), 10, 10)
        painter.setBrush(QColor(HUD_COLORS["switch_thumb"]))
        painter.drawEllipse(QRectF(22 if self.isChecked() else 8, 8, 14, 14))
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(HUD_COLORS["focus"]), 2))
            painter.drawRoundedRect(QRectF(2, 2, 40, 26), 13, 13)


_SUMMARIES = {
    "update_check_on_startup": "Ask GitHub about new releases when the installed app starts.",
    "gesture_snap_enabled": "Use your webcam for hand gestures. Frames stay in memory on this computer.",
    "open_logs_on_startup": "Show Logs when the desktop app starts.",
    "tts_piper_voice": "Missing voices download when selected. Speech stays on this computer.",
    "tts_kokoro_voice": "Kokoro downloads its model and voices on first use. Speech stays on this computer.",
    "llm_api_key": "Send this key to the configured model server with requests.",
    "embedding_api_key": "Send this key to the embedding server. An empty field uses the chat key.",
    "early_cloud_requests": "Your provider may receive unfinished requests, even if you stop. This can cost extra.",
    "screen_awareness_enabled": "On request, send the screen image and text to the answering model, including cloud providers.",
    "web_search_enabled": "Send search terms to a search engine when online information is needed.",
    "wikipedia_fallback_enabled": "Send the search to Wikipedia if other searches fail.",
    "brave_search_api_key": "Allow Brave to receive fallback searches. Usage limits or charges may apply.",
    "apple_music_enabled": "Send song, album and artist searches to Apple. Playlist names stay on this computer.",
    "low_power_mode": "Unload idle models sooner. The next reply may take longer.",
    "activity_log_enabled": "Keep a local history of apps, redacted window titles and idle time, and recall opened files.",
    "document_search_enabled": "Index text, PDF and Word files from selected folders on this computer.",
    "location_cgnat_resolve_public_ip": "Contact a public address service to discover this computer’s public IP address.",
    "smarthome_enabled": "Share device commands with your local Home Assistant or MQTT hub. Sensitive changes need confirmation.",
    "api_base_url": "Changing the provider address requires its key again. Use HTTPS except on loopback.",
    "llm_provider": "The selected server receives local model requests, including background work.",
    "embedding_provider": "The embedding server receives text for memory searches.",
    "fast_commands_enabled": "Run clear, simple commands without waiting for a model.",
    "wake_overlay_enabled": "Light the edges of the screen while Jarvis listens and replies.",
    "tts_enabled": "Read voice replies aloud. Typed replies stay silent.",
    "personality": "Choose the tone of replies in every mode.",
    "file_delete_enabled": "Allow file deletion inside your home folder, subject to confirmation.",
    "whisper_model": "Larger models can improve accuracy and need more memory.",
    "remote_access_enabled": "Share chat with paired phones on your private network.",
    "voice_link_enabled": "Accept voice requests from Home Assistant on your private network.",
}


def _summary(fm):
    if fm.key in _SUMMARIES:
        return _SUMMARIES[fm.key]
    if fm.key in ("api_enabled", "codex_enabled", "claude_enabled", "autopilot_diagnostics"):
        return fm.description
    if len(fm.description) < 106:
        return fm.description
    return fm.description.partition(". ")[0].rstrip(".") + "."


def needs_restart(key):
    """The daemon holds startup settings except for the desktop and live controls."""
    if key in LIVE_ASSISTANT_KEYS or key in {"orb_colour", "open_logs_on_startup", "appearance", "update_check_on_startup", "wake_overlay_enabled",
               "ready_sound_enabled", "gesture_snap_pointer_ring", "activity_log_paused", "api_key"}:
        return False
    if key.partition("_")[0] in PROVIDERS and ("_share_" in key or key.endswith("_recent_dialogue_messages")):
        return False
    return True


class _WrappedItemDelegate(QStyledItemDelegate):
    """Wrap list item text inside the stylesheet-padded text rectangle."""

    def sizeHint(self, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        widget = self.parent()
        if widget is None:
            return super().sizeHint(option, index)
        style = widget.style()
        view_w = widget.viewport().width() if widget.viewport().width() > 0 else opt.rect.width()
        if view_w <= 0:
            return super().sizeHint(option, index)
        probe = QStyleOptionViewItem(opt)
        probe.rect = QRect(0, 0, view_w, 1000)
        text_rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, probe, widget)
        inset_w = max(0, probe.rect.width() - text_rect.width())
        inset_h = max(0, probe.rect.height() - text_rect.height())
        h_margin = style.pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, probe, widget) + 1
        avail_text_w = max(1, view_w - inset_w - 2 * h_margin)
        wrapped = opt.fontMetrics.boundingRect(
            0, 0, avail_text_w, 10000, Qt.TextFlag.TextWordWrap, opt.text
        )
        content_w = wrapped.width() + 2 * h_margin
        content_h = max(opt.fontMetrics.height(), wrapped.height())
        base_h = style.sizeFromContents(
            QStyle.ContentsType.CT_ItemViewItem, opt, QSize(content_w, content_h), widget
        ).height()
        # QStyleSheetStyle sizes CT_ItemViewItem from a single line, so keep height for wrapped lines.
        line_gap = max(0, base_h - opt.fontMetrics.height() - inset_h)
        return QSize(view_w, max(base_h, content_h + inset_h + line_gap))


class SettingsWindow(QDialog):
    """One scroll area per page. Each edit commits only its own values."""
    setting_changed = pyqtSignal(dict)
    restart_requested = pyqtSignal()

    def __init__(self, parent=None, *, daemon_owner=None, running=False):
        super().__init__(parent)
        self._daemon_owner = daemon_owner
        self.setWindowTitle("Jarvis Settings")
        self.setMinimumSize(720, 480)
        area = self.screen().availableGeometry()
        self.resize(min(940, area.width() - 32), min(690, area.height() - 64))
        self._running = running
        self._daemon_state = getattr(daemon_owner, "_settings_state", "listening" if running else "stopped")
        self._writing = True
        self._widgets = {}
        self._rows = {}
        self._errors = {}
        self._groups = []
        self._more = {}
        self._special = {}
        self._reveal = None
        self._config_path = default_config_path()
        saved = read_migrated_config(self._config_path)
        self._defaults = get_default_config()
        extension_fields, extension_pages, extension_defaults = _extension_settings({**self._defaults, **saved})
        self._defaults = {**extension_defaults, **self._defaults}
        self._merged = {**self._defaults, **saved}
        self._startup, self._restart_keys = getattr(daemon_owner, "_settings_baseline", None) or (
            dict(self._merged), set())
        if running and daemon_owner is not None:
            daemon_owner._settings_baseline = self._startup, self._restart_keys
        self._fields = fields_for_platform(_reported_model_choices(FIELD_METADATA, self._config_path.parent),
                                           sys.platform) + extension_fields
        self._face = getattr(daemon_owner, "face_window", None)
        if self._face is not None:
            from desktop_app.orb_window import MIN_SIZE, MAX_SIZE
            index = next(i for i, fm in enumerate(self._fields) if fm.key == "orb_colour")
            self._fields[index + 1:index + 1] = [
                FieldMeta("orb_size", "Orb size", "Width of the floating orb.", "general", "int",
                          min_val=MIN_SIZE, max_val=MAX_SIZE, suffix="px", section="Floating orb"),
                FieldMeta("orb_on_top", "Always on Top", "Keep the orb above other windows.",
                          "general", "bool", section="Floating orb"),
            ]
            self._merged.update(orb_size=self._face.width(), orb_on_top=self._face.on_top)
        self._categories = CATEGORIES + extension_pages
        self._field_by_key = {f.key: f for f in self._fields}
        apply_theme(self)
        self._build_ui()
        self._display = {f.key: self._get_value(f) for f in self._fields}
        self._writing = False
        self._refresh_visibility()
        if self._face is not None:
            from desktop_app.orb_widget import orb_colour
            self._face.options_changed.connect(self._sync_orb)
            orb_colour().changed.connect(self._sync_orb)
        self._watch = QTimer(self)
        self._watch.setInterval(750)
        self._watch.timeout.connect(self._sync_external)
        self._watch.start()
        if any(f.field_type == "device" for f in self._fields):
            self._device_worker = _InputDevicesWorker()
            self._device_worker.devices_ready.connect(
                self._on_input_devices_ready, Qt.ConnectionType.QueuedConnection
            )
            self._device_worker.start()

    def _on_input_devices_ready(self, devices: list) -> None:
        from PyQt6 import sip

        if sip.isdeleted(self):
            return
        prev_writing = self._writing
        self._writing = True
        try:
            for fm in self._fields:
                if fm.field_type != "device":
                    continue
                combo = self._widgets.get(fm.key)
                if combo is None or sip.isdeleted(combo):
                    continue
                selected = combo.currentData()
                combo.clear()
                for val, display in devices:
                    combo.addItem(display, val)
                cur_str = str(selected) if selected not in (None, "") else ""
                idx = combo.findData(cur_str)
                if idx < 0 and cur_str:
                    combo.addItem(_saved_device_label(cur_str, devices), cur_str)
                    idx = combo.count() - 1
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                self._display[fm.key] = self._get_value(fm)
        finally:
            self._writing = prev_writing

    def _build_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(max(187, self.fontMetrics().horizontalAdvance("Computer control") + 56))
        nav = QVBoxLayout(sidebar)
        nav.setContentsMargins(10, 16, 10, 10)
        nav.setSpacing(10)
        self.search = QLineEdit()
        self.search.setObjectName("settingsSearch")
        self.search.setPlaceholderText("Search settings")
        self.search.setAccessibleName("Search settings")
        self.search.setClearButtonEnabled(True)
        self.search.installEventFilter(self)
        QShortcut(QKeySequence.StandardKey.Find, self, activated=self.search.setFocus)
        nav.addWidget(self.search)
        self._sidebar = QListWidget()
        self._sidebar.setObjectName("nav")
        self._sidebar.setAccessibleName("Settings pages")
        nav.addWidget(self._sidebar)
        self.results = QListWidget()
        self.results.setObjectName("searchResults")
        self.results.setAccessibleName("Matching settings")
        self.results.setWordWrap(True)
        self.results.setResizeMode(QListView.ResizeMode.Adjust)
        self.results.setItemDelegate(_WrappedItemDelegate(self.results))
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results.hide()
        nav.addWidget(self.results)
        self.search.textChanged.connect(self._search)
        self.search.returnPressed.connect(lambda: self._open_result(self.results.currentItem()))
        self.results.itemClicked.connect(self._open_result)
        self.results.itemActivated.connect(self._open_result)
        layout.addWidget(sidebar)
        # Polish both lists before adding or selecting items so cached row positions match the stylesheet.
        self._sidebar.ensurePolished()
        self.results.ensurePolished()
        main = QVBoxLayout()
        main.setSpacing(0)
        self._pages = QStackedWidget()
        self._page_items = {}
        for category, title in self._categories:
            fields = [fm for fm in self._fields if fm.category == category]
            if not fields:
                continue
            self._pages.addWidget(self._page(category, title, fields))
            item = QListWidgetItem(title)
            self._sidebar.addItem(item)
            self._page_items[category] = item
        self._sidebar.currentRowChanged.connect(self._pages.setCurrentIndex)
        self._sidebar.setCurrentRow(0)
        main.addWidget(self._pages, 1)
        main.addWidget(divider())
        bar = QHBoxLayout()
        bar.setContentsMargins(26, 10, 26, 12)
        self.save_status = self._hint("")
        bar.addWidget(self.save_status, 1)
        self.restart = QPushButton("Restart Jarvis")
        self.notice = self.restart
        self.restart.clicked.connect(lambda: self.restart_requested.emit())
        bar.addWidget(self.restart)
        main.addLayout(bar)
        layout.addLayout(main, 1)
        self._wire_inputs()
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

    def _page(self, category, title, fields):
        viewport = QScrollArea()
        viewport.setWidgetResizable(True)
        viewport.setFrameShape(QFrame.Shape.NoFrame)
        viewport.setAccessibleName(title)
        page = QWidget()
        page.setObjectName("settingsPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(26, 19, 26, 28)
        layout.setSpacing(0)
        heading = QLabel(title)
        heading.setObjectName("title")
        layout.addWidget(heading)
        layout.addSpacing(10)
        for section, members in groupby(fields, key=lambda f: f.section):
            group = list(members)
            if group[0].column:
                self._privacy_table(layout, group)
                continue
            if section and section not in ("Appearance", "Replies") and category != "general":
                header = self._section_heading(section)
                header.setContentsMargins(0, 17, 0, 6)
                layout.addWidget(header)
                self._groups.append((header, group))
            if section == "Calendar and email":
                layout.addWidget(self._build_accounts_page())
                self._special["Calendar and email accounts"] = (category, self.accounts_page)
            basic, extra = [], []
            for fm in group:
                (extra if fm.advanced and category != "advanced" else basic).append(fm)
            for fm in basic:
                layout.addWidget(self._row(fm))
                if fm.key in ("activity_log_enabled", "document_search_enabled"):
                    self._add_privacy_actions(layout, fm.key)
            if section == "Replies":
                box = QWidget()
                line = QHBoxLayout(box)
                line.setContentsMargins(0, 4, 0, 8)
                self.active = self._hint("")
                line.addWidget(self.active, 1)
                self.use_provider = QPushButton()
                self.use_provider.clicked.connect(self._activate_provider)
                line.addWidget(self.use_provider)
                layout.addWidget(box)
            if extra:
                more_wrap = QWidget()
                more_layout = QVBoxLayout(more_wrap)
                more_layout.setContentsMargins(0, 0, 0, 10)
                more_layout.setSpacing(0)
                more = QPushButton("More options")
                more.setAccessibleName(f"More options for {section}")
                more.setObjectName("disclosure")
                more.setCheckable(True)
                more.toggled.connect(lambda on, b=more: b.setText("Fewer options" if on else "More options"))
                more.toggled.connect(self._refresh_visibility)
                more_layout.addWidget(more, 0, Qt.AlignmentFlag.AlignLeft)
                layout.addWidget(more_wrap)
                self._groups.append((more_wrap, extra))
                for fm in extra:
                    self._more[fm.key] = more
                    layout.addWidget(self._row(fm))
            if section == "Voice recognition":
                layout.addWidget(self._build_voice_footer())
                self._special["Voice enrolment"] = (category, self._voice_status_label)
            if section == "Chatterbox voice":
                layout.addWidget(self._build_voice_panel())
                self._special["Preview voice"] = (category, self.voice_panel)
            if section == "MQTT":
                layout.addWidget(self._build_smart_home_page())
                self._groups.append((self.smart_home_page, group))
        if category == "connections":
            layout.addWidget(self._section_heading("Tool servers (MCP)"))
            layout.addWidget(self._build_mcp_page())
            self._special["Tool servers (MCP)"] = (category, self._mcp_list)
        if category == "computer" and sys.platform == "win32":
            layout.addWidget(self._build_windows_footer())
            self._wire_windows_status()
        if category == "advanced":
            reset = QPushButton("Reset to defaults")
            reset.setObjectName("danger")
            reset.clicked.connect(self._on_reset)
            layout.addSpacing(20)
            layout.addWidget(reset, 0, Qt.AlignmentFlag.AlignLeft)
            self._special["Reset to defaults"] = (category, reset)
        layout.addStretch(1)
        viewport.setWidget(page)
        return viewport

    def _control(self, fm):
        widget = self._create_widget(fm)
        self._widgets[fm.key] = widget
        name = fm.label if not fm.column else f"{fm.label}, {PROVIDERS[fm.column]}"
        widget.setAccessibleName(name)
        widget.setAccessibleDescription(fm.description)
        if fm.field_type in ("choice", "device"):
            widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            widget.setMinimumContentsLength(17)
            widget.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if fm.field_type == "list":
            widget._list_widget.setAccessibleName(name)
        if fm.field_type == "secret":
            widget._edit.setAccessibleName(name)
        if fm.field_type == "int" and fm.nullable:
            widget._spin.setAccessibleName(name)
            widget._check.setAccessibleName("Custom " + name)
        return widget

    def _row(self, fm):
        row = QWidget()
        self._rows[fm.key] = row
        outer = QVBoxLayout(row)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(divider())
        inner = QWidget()
        grid = QGridLayout(inner)
        grid.setContentsMargins(0, 11, 0, 11)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(0, 1)
        title = QLabel(fm.label)
        title.setObjectName("settingName")
        title.setWordWrap(True)
        widget = self._control(fm)
        title.setBuddy(widget)
        grid.addWidget(title, 0, 0)
        summary = _summary(fm)
        hint = self._hint(summary)
        grid.addWidget(hint, 1, 0)
        if fm.field_type in ("list", "text", "secret") or (fm.field_type == "int" and fm.nullable):
            grid.addWidget(widget, 3, 0, 1, 2)
        else:
            if fm.field_type in ("str", "choice", "device"):
                widget.setFixedWidth(213)
            elif fm.field_type in ("int", "float"):
                widget.setMinimumWidth(113)
            grid.addWidget(widget, 0, 1, 2, 1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if fm.description != summary and fm.description:
            learn = QPushButton("Learn more")
            learn.setObjectName("disclosure")
            learn.setAccessibleName("Learn more about " + fm.label)
            learn.setCheckable(True)
            full = self._hint(fm.description)
            full.hide()
            learn.toggled.connect(full.setVisible)
            learn.toggled.connect(lambda on: learn.setText("Show less" if on else "Learn more"))
            grid.addWidget(learn, 2, 0, Qt.AlignmentFlag.AlignLeft)
            grid.addWidget(full, 4, 0, 1, 2)
        error = self._hint("")
        error.setObjectName("settingError")
        error.hide()
        self._errors[fm.key] = error
        grid.addWidget(error, 5, 0, 1, 2)
        if fm.key == "autopilot_brain":
            from .autopilot_status import AutopilotStatus
            self.autopilot_status = AutopilotStatus(widget)
            grid.addWidget(self.autopilot_status, 6, 0, 1, 2)
        if fm.key == "autopilot_diagnostics":
            box = QWidget()
            actions = QHBoxLayout(box)
            actions.setSpacing(8)
            actions.setContentsMargins(0, 6, 0, 0)
            for label, role, delete in (("Open folder", "secondary", False), ("Delete logs", "danger", True)):
                button = QPushButton(label)
                button.setAccessibleName(label + " for Autopilot")
                set_role(button, role)
                button.clicked.connect(partial(self._autopilot_logs, delete))
                actions.addWidget(button)
                self._special[label] = ("computer", button)
            actions.addStretch()
            grid.addWidget(box, 6, 0, 1, 2)
        outer.addWidget(inner)
        return row

    def _autopilot_logs(self, delete):
        try:
            directory = diagnostics.folder(self._merged["db_path"])
            if delete:
                if QMessageBox.question(
                    self, "Delete Autopilot logs?", "Delete all saved Autopilot logs on this PC? This cannot be undone.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No
                ) != QMessageBox.StandardButton.Yes:
                    return
                diagnostics.prune(directory, delete_all=True)
            else:
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
                    raise OSError
            self._error("autopilot_diagnostics", "")
        except (OSError, TypeError, ValueError):
            self._error("autopilot_diagnostics", "Some logs could not be deleted. End Autopilot and try again."
                        if delete else "Could not open the Autopilot logs folder.")

    def _add_privacy_actions(self, layout: QVBoxLayout, key: str) -> None:
        from desktop_app import activity_menu, documents_menu

        def add_button(label, role, callback):
            button = QPushButton(label)
            set_role(button, role)
            button.clicked.connect(callback)
            layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignLeft)
            self._special[label] = ("privacy", button)
            return button

        if key == "activity_log_enabled":
            def delete_activity():
                if activity_menu.confirm_delete(self):
                    activity_menu.send_request(self._daemon_owner, "delete")

            add_button("Delete Activity History…", "danger", delete_activity)
            return

        def change_index(action):
            if documents_menu.confirm_change(self, action):
                documents_menu.send_request(self._daemon_owner, action)

        rebuild = add_button("Rebuild Document Index…", "secondary", lambda: change_index("rebuild"))
        self._rebuild_index = rebuild
        add_button("Delete Document Index…", "danger", lambda: change_index("delete"))

    def _privacy_table(self, layout, fields):
        intro = self._hint("Only the answering provider (OpenAI, Anthropic or your API provider) receives these details. "
                           "New providers have no access to your calendar, email, documents, activity log or smart home.")
        layout.addWidget(intro)
        grid = QGridLayout()
        grid.setContentsMargins(0, 14, 0, 10)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 1)
        grid.setColumnMinimumWidth(0, 208)
        grid.addWidget(self._section_heading("What each provider can see"), 0, 0)
        for col, name in enumerate(PROVIDERS.values(), 1):
            title = self._hint(name)
            title.setAlignment(Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(title, 0, col)
        for suffix in (*SHARING, "recent_dialogue_messages"):
            cells = [f for f in fields if f.key == f"{f.column}_{suffix}"]
            if not cells:
                continue
            row = grid.rowCount()
            grid.addWidget(divider(), row, 0, 1, 4)
            text = QVBoxLayout()
            text.setSpacing(2)
            label = QLabel(cells[0].label)
            label.setWordWrap(True)
            text.addWidget(label)
            if suffix in SHARING:
                text.addWidget(self._hint(SHARING[suffix][1]))
            grid.addLayout(text, row + 1, 0)
            for col, fm in enumerate(cells, 1):
                widget = self._control(fm)
                if isinstance(widget, QSpinBox):
                    widget.setObjectName("sharingLimit")
                    widget.setFixedWidth(max(68, widget.fontMetrics().horizontalAdvance("00") + 46))
                self._rows[fm.key] = widget
                grid.addWidget(widget, row + 1, col, Qt.AlignmentFlag.AlignCenter)
                self._errors[fm.key] = self._hint("")
                self._errors[fm.key].hide()
                grid.addWidget(self._errors[fm.key], row + 2, col)
        layout.addLayout(grid)

    def _section_heading(self, title):
        label = QLabel(title)
        label.setObjectName("section_title")
        label.setWordWrap(True)
        return label

    def _hint(self, text):
        label = QLabel(text)
        label.setObjectName("hint")
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        return label

    def _create_widget(self, fm: FieldMeta) -> QWidget:
        """Create the appropriate input widget for a field."""
        current = self._merged.get(fm.key)

        if fm.field_type == "bool":
            w = Switch()
            w.setChecked(diagnostics.enabled(current) if fm.key == "autopilot_diagnostics" else current is True)
            w.setToolTip(fm.description)
            return w

        if fm.field_type == "int":
            if fm.nullable:
                return self._create_nullable_int(fm, current)
            w = QSpinBox()
            w.setMinimum(int(fm.min_val) if fm.min_val is not None else -999999)
            w.setMaximum(int(fm.max_val) if fm.max_val is not None else 999999)
            w.setSingleStep(int(fm.step) if fm.step else 1)
            if fm.suffix:
                w.setSuffix(f" {fm.suffix}")
            try:
                w.setValue(int(current) if current is not None else 0)
            except (TypeError, ValueError):
                w.setValue(0)
            w.setToolTip(fm.description)
            return w

        if fm.field_type == "float":
            w = QDoubleSpinBox()
            w.setDecimals(_decimals(fm.step))
            w.setMinimum(fm.min_val if fm.min_val is not None else -999999.0)
            w.setMaximum(fm.max_val if fm.max_val is not None else 999999.0)
            w.setSingleStep(fm.step if fm.step else 0.1)
            if fm.suffix:
                w.setSuffix(f" {fm.suffix}")
            try:
                w.setValue(float(current) if current is not None else 0.0)
            except (TypeError, ValueError):
                w.setValue(0.0)
            w.setToolTip(fm.description)
            return w

        if fm.field_type == "choice":
            w = QComboBox()
            for val, display in (fm.choices or []):
                w.addItem(display, val)
            # Set current value
            cur_str = str(current) if current is not None else ""
            idx = w.findData(cur_str)
            if idx < 0 and cur_str:
                # A value set by hand that the list does not offer stays visible and is saved unchanged.
                w.addItem(cur_str, cur_str)
                idx = w.count() - 1
            if idx >= 0:
                w.setCurrentIndex(idx)
            w.setToolTip(fm.description)
            return w

        if fm.field_type == "device":
            w = QComboBox()
            w.addItem("System Default", "")
            cur_str = str(current) if current not in (None, "") else ""
            if cur_str:
                w.addItem(f"{cur_str} (checking)", cur_str)
                w.setCurrentIndex(1)
            w.setToolTip(fm.description)
            return w

        if fm.field_type == "list":
            return self._create_list_widget(fm, current)

        if fm.field_type == "secret":
            return self._create_secret_widget(fm)

        if fm.field_type == "text":
            w = QPlainTextEdit()
            w.setPlainText(str(current) if current not in (None, "") else "")
            w.setFixedHeight(max(96, self.fontMetrics().height() * 5))
            w.setToolTip(fm.description)
            return w

        # Default: string field
        w = QLineEdit()
        w.setText(str(current) if current not in (None, "") else "")
        if fm.nullable:
            w.setPlaceholderText("Not set")
        w.setToolTip(fm.description)
        return w

    def _create_secret_widget(self, fm):
        container = QWidget()
        line = QHBoxLayout(container)
        line.setContentsMargins(0, 0, 0, 0)
        status, edit, store, remove = QLabel(), QLineEdit(), QPushButton("Store key"), QPushButton("Remove")
        edit.setEchoMode(QLineEdit.EchoMode.Password)
        edit.setPlaceholderText("Enter a key")
        for control in (status, edit, store, remove):
            line.addWidget(control, int(control is edit))
        container._edit, container._status = edit, status
        container._store, container._remove = store, remove

        def refresh(*_):
            edit.clear()
            stored = (bool(api_connection.read_key(self._current("api_base_url"))) if fm.key == "api_key"
                      else credentials.has_secret(fm.key))
            status.setText("Stored" if stored else "Not set")
            set_role(status, "status-success" if stored else "status-muted")
            remove.setEnabled(stored)
            store.setEnabled(False)

        def change(deleting):
            text = edit.text().strip()
            if deleting and QMessageBox.question(
                self, "Remove key?", "Delete the stored key for this connection?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No
            ) != QMessageBox.StandardButton.Yes:
                return
            if fm.key == "api_key":
                address = self._current("api_base_url")
                if not deleting and (not api_connection.base_address(address) or not api_connection.valid_key(text)
                                     or address != self._merged.get("api_base_url")):
                    self._error(fm.key, "Check the address and enter a valid key.")
                    return
                ok = api_connection.remove_key() if deleting else api_connection.store_key(address, text)
            else:
                ok = credentials.delete_secret(fm.key) if deleting else credentials.set_secret(fm.key, text)
            if ok:
                refresh()
                if fm.key == "api_key":
                    self.autopilot_status.refresh()
                self._error(fm.key, "")
                if needs_restart(fm.key):
                    self._restart_keys.add(fm.key)
                self._refresh_visibility()
            else:
                self._error(fm.key, "Could not update the credential store. Check that it is unlocked.")

        if fm.key == "api_key":
            self._widgets["api_base_url"].textChanged.connect(refresh)
        edit.textChanged.connect(lambda value: store.setEnabled(bool(value.strip())))
        store.clicked.connect(lambda: change(False))
        remove.clicked.connect(lambda: change(True))
        container._refresh = refresh
        refresh()
        return container

    def _create_nullable_int(self, fm: FieldMeta, current: Any) -> QWidget:
        """Create a combo + spinbox for an int field that can be None."""
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        check = QCheckBox("Custom")
        spin = QSpinBox()
        spin.setMinimum(int(fm.min_val) if fm.min_val is not None else 0)
        spin.setMaximum(int(fm.max_val) if fm.max_val is not None else 999999)
        spin.setSingleStep(int(fm.step) if fm.step else 1)
        if fm.suffix:
            spin.setSuffix(f" {fm.suffix}")

        has_value = current is not None
        check.setChecked(has_value)
        spin.setEnabled(has_value)
        try:
            spin.setValue(int(current) if has_value else 0)
        except (TypeError, ValueError):
            spin.setValue(0)

        check.toggled.connect(spin.setEnabled)

        layout.addWidget(check)
        layout.addWidget(spin, 1)

        # Store both widgets for value extraction
        container._check = check  # type: ignore[attr-defined]
        container._spin = spin  # type: ignore[attr-defined]
        container.setToolTip(fm.description)
        return container

    def _create_list_widget(self, fm: FieldMeta, current: Any) -> QWidget:
        """Create a list editor with add/remove buttons."""
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        list_w = QListWidget()
        list_w.setMinimumHeight(100)
        list_w.setMaximumHeight(160)
        list_w.setToolTip(fm.description)

        # Populate with current values
        if isinstance(current, list):
            for item in current:
                if isinstance(item, str) and item.strip():
                    list_w.addItem(item.strip())

        layout.addWidget(list_w)

        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(6)

        add_btn = QPushButton("+ Add")
        edit_btn = QPushButton("Edit")
        remove_btn = QPushButton("− Remove")
        for button in (add_btn, edit_btn, remove_btn):
            button.setProperty("compact", True)
        btn_layout.addWidget(add_btn)
        btn_layout.addWidget(edit_btn)
        btn_layout.addWidget(remove_btn)
        btn_layout.addStretch()

        layout.addLayout(btn_layout)

        def _on_add():
            text, ok = QInputDialog.getText(
                self, f"Add {fm.label}",
                "Enter value (e.g. 'wrong -> right'):",
            )
            if ok and text.strip():
                list_w.addItem(text.strip())

        def _on_edit():
            item = list_w.currentItem()
            if item is None:
                return
            text, ok = QInputDialog.getText(
                self, f"Edit {fm.label}",
                "Edit value:",
                text=item.text(),
            )
            if ok and text.strip():
                item.setText(text.strip())

        def _on_remove():
            row = list_w.currentRow()
            if row >= 0:
                list_w.takeItem(row)

        add_btn.clicked.connect(_on_add)
        edit_btn.clicked.connect(_on_edit)
        remove_btn.clicked.connect(_on_remove)

        # Store the list widget for value extraction
        container._list_widget = list_w  # type: ignore[attr-defined]
        return container

    # -- MCP management page ------------------------------------------------

    def _build_windows_footer(self) -> QWidget:
        """Read-only capability status and confirmation policy summary."""
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        status_group = QGroupBox("Status")
        status_layout = QVBoxLayout(status_group)
        self._windows_status_label = QLabel()
        self._windows_status_label.setWordWrap(True)
        status_layout.addWidget(self._windows_status_label)
        layout.addWidget(status_group)

        safety_group = QGroupBox("Safety and confirmation")
        safety_layout = QVBoxLayout(safety_group)
        safety_label = QLabel("\n".join(SAFETY_SUMMARY_LINES))
        safety_label.setWordWrap(True)
        safety_layout.addWidget(safety_label)
        note = QLabel("These rules are fixed and cannot be switched off here.")
        note.setObjectName("hint")
        safety_layout.addWidget(note)
        layout.addWidget(safety_group)

        self._windows_config_note = QLabel(
            "Set in config.json, with no rows here: " + ", ".join(CONFIG_ONLY_WINDOWS_KEYS)
            + ". See " + ", ".join(CONFIG_ONLY_WINDOWS_SPECS) + "."
        )
        self._windows_config_note.setWordWrap(True)
        self._windows_config_note.setObjectName("hint")
        layout.addWidget(self._windows_config_note)
        return box

    def _build_voice_panel(self) -> QWidget:
        """Download state, graphics card information and the Preview button for the chosen voice."""
        from desktop_app.voice_panel import VoicePanel

        self.voice_panel = VoicePanel(self._current, self._assistant_name)
        return self.voice_panel

    def _assistant_name(self) -> str:
        return str(self._current("wake_word") or "Jarvis").strip().capitalize()

    def _build_voice_footer(self) -> QWidget:
        """Enrolment status and deletion for the stored voiceprint."""
        group = QGroupBox("Voice enrolment")
        layout = QVBoxLayout(group)
        self._voice_status_label = QLabel()
        self._voice_status_label.setWordWrap(True)
        layout.addWidget(self._voice_status_label)
        self._voice_hint_label = QLabel(
            "Enrol by running  python scripts/enrol_voice.py  and reading the prompts aloud. "
            "The voiceprint stays on this computer next to config.json and is never sent anywhere."
        )
        self._voice_hint_label.setWordWrap(True)
        self._voice_hint_label.setObjectName("hint")
        layout.addWidget(self._voice_hint_label)
        self._delete_voiceprint_button = QPushButton("Delete my voiceprint")
        self._delete_voiceprint_button.setObjectName("danger")
        self._delete_voiceprint_button.clicked.connect(self._delete_voiceprint)
        layout.addWidget(self._delete_voiceprint_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._refresh_voice_status()
        return group

    def _refresh_voice_status(self) -> None:
        from jarvis.listening import voiceprint

        enrolled = voiceprint.has_voiceprint()
        self._voice_status_label.setText("Voice enrolled" if enrolled else "Voice not enrolled")
        set_role(self._voice_status_label, "status-success" if enrolled else "status-muted")
        self._delete_voiceprint_button.setEnabled(enrolled)

    def _delete_voiceprint(self) -> None:
        from jarvis.listening import voiceprint

        reply = QMessageBox.question(
            self, "Delete voiceprint",
            "Delete your enrolled voiceprint? Speaker verification stops working until you enrol again.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            voiceprint.delete_voiceprint()
        self._refresh_voice_status()

    def _wire_windows_status(self) -> None:
        """Keep the status panel in step with the two toggles."""
        for key in ("fast_commands_enabled", "windows_tools_enabled"):
            self._widgets[key].toggled.connect(self._refresh_windows_status)
        self._refresh_windows_status()

    def _refresh_windows_status(self, *_args) -> None:
        self._windows_status_label.setText("\n".join(windows_status_lines(
            self._widgets["fast_commands_enabled"].isChecked(),
            self._widgets["windows_tools_enabled"].isChecked(),
        )))

    def _wire_inputs(self):
        for fm in self._fields:
            w = self._widgets[fm.key]
            save = partial(self._edit, fm)
            if fm.key == "reply_mode":
                w.currentIndexChanged.connect(self._refresh_visibility)
            elif fm.field_type == "bool":
                w.toggled.connect(save)
            elif fm.field_type in ("choice", "device"):
                w.currentIndexChanged.connect(save)
            elif fm.field_type in ("float", "int"):
                spin = getattr(w, "_spin", w)
                spin.setKeyboardTracking(False)
                spin.valueChanged.connect(save)
                if hasattr(w, "_check"):
                    w._check.toggled.connect(save)
            elif fm.field_type == "str":
                w.editingFinished.connect(save)
            elif fm.field_type == "text":
                w.setProperty("setting", fm.key)
                w.installEventFilter(self)
                w.setTabChangesFocus(True)
            elif fm.field_type == "list":
                model = w._list_widget.model()
                model.rowsInserted.connect(save)
                model.rowsRemoved.connect(save)
                model.dataChanged.connect(save)
        for key in ("tts_enabled", "tts_engine", "tts_piper_voice", "tts_piper_model_path"):
            widget = self._widgets[key]
            signal = (getattr(widget, "toggled", None) or getattr(widget, "currentIndexChanged", None)
                      or getattr(widget, "textChanged", None))
            signal.connect(self.voice_panel.refresh)
        self.voice_panel.refresh()

    def eventFilter(self, widget, event):
        if event.type() == QEvent.Type.FocusOut and isinstance(widget, QPlainTextEdit):
            self._edit(self._field_by_key[widget.property("setting")])
        if widget is self.search and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Down and self.results.count():
                self.results.setFocus()
                return True
            if event.key() == Qt.Key.Key_Escape and self.search.text():
                self.search.clear()
                return True
        return super().eventFilter(widget, event)

    def _relayout_lists(self) -> None:
        for view in self.findChildren(QListWidget):
            view.ensurePolished()
            view.doItemsLayout()

    def refresh_appearance(self, _previous=None) -> None:
        self._relayout_lists()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._relayout_lists()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.DevicePixelRatioChange,
        ) and hasattr(self, "_sidebar"):
            self._relayout_lists()

    def _search(self, text):
        terms = text.casefold().split()
        self._sidebar.setVisible(not terms)
        self.results.setVisible(bool(terms))
        self.results.clear()
        if not terms:
            return
        entries = []
        for fm in self._fields:
            name = fm.label
            if fm.column:
                name += " · " + PROVIDERS[fm.column]
            elif fm.section in PROVIDERS.values():
                name = fm.section + " · " + name
            entries.append((fm.key, name, " ".join((fm.description, fm.section, fm.key.replace("_", " "),
                                                     SEARCH_ALIASES.get(fm.key, "")))))
        entries.extend((key, key, "") for key in self._special)
        for key, name, detail in entries:
            if all(term in (name + " " + detail).casefold() for term in terms):
                item = QListWidgetItem(name)
                item.setData(Qt.ItemDataRole.UserRole, key)
                self.results.addItem(item)
        if self.results.count():
            self.results.setCurrentRow(0)
        else:
            item = QListWidgetItem("No matching settings")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.results.addItem(item)
        self.results.ensurePolished()
        self.results.doItemsLayout()

    def _open_result(self, item):
        if not item:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        if not key:
            return
        self.search.clear()
        if key in self._special:
            category, widget = self._special[key]
        else:
            fm = self._field_by_key[key]
            category, widget = fm.category, self._widgets[key]
            if category == "assistant" and fm.section in (*PROVIDERS.values(), "Local"):
                mode = fm.key.partition("_")[0]
                combo = self._widgets["reply_mode"]
                combo.setCurrentIndex(combo.findData(mode if mode in PROVIDERS else "local"))
            if key in self._more:
                self._more[key].setChecked(True)
            # Revealing a conditional row must never turn its parent feature on.
            self._reveal = key
        self._sidebar.setCurrentItem(self._page_items[category])
        self._refresh_visibility()
        target = getattr(widget, "_edit", getattr(widget, "_list_widget", widget))
        target.setFocus(Qt.FocusReason.ShortcutFocusReason)
        page = self._pages.currentWidget()
        QTimer.singleShot(0, lambda: page.ensureWidgetVisible(widget, 8, 48))

    def _current(self, key):
        fm = self._field_by_key.get(key)
        if fm is not None and key in self._widgets:
            return self._get_value(fm)
        return self._merged.get(key)

    def _eligible(self, fm):
        if fm.key == self._reveal:
            return True
        if fm.section == "Local" and self._current("reply_mode") != "local":
            return False
        if fm.section == "Autopilot" and fm.shown_when:
            # The Assistant picker can be inspecting an inactive provider.
            return bool(fm.shown_when(self._merged.get))
        return fm.shown_when is None or bool(fm.shown_when(self._current))

    def is_field_shown(self, key):
        return key in self._rows and not self._rows[key].isHidden()

    def visible_pages(self):
        return [item.text() for item in self._page_items.values() if not item.isHidden()]

    def _refresh_visibility(self, *_):
        if self._writing or not hasattr(self, "use_provider"):
            return
        if self.sender() is self._widgets.get("reply_mode"):
            self._reveal = None
        for fm in self._fields:
            show = self._eligible(fm) and (fm.key not in self._more or self._more[fm.key].isChecked())
            self._rows[fm.key].setVisible(show)
        for group, fields in self._groups:
            group.setVisible(any(self._eligible(fm) for fm in fields))
        chosen = self._current("reply_mode")
        allowed = chosen == "local" or self._current(f"{chosen}_enabled") is True
        current = self._merged.get("reply_mode", "local")
        if current != "local" and self._merged.get(f"{current}_enabled") is not True:
            current = "local"
        label = PROVIDERS.get(chosen, "Local")
        self.active.setText("Selected for replies · " + PROVIDERS.get(current, "Local"))
        self.use_provider.setText("Use " + label)
        self.use_provider.setVisible(chosen != current)
        self.use_provider.setEnabled(allowed and chosen != current)
        self._rebuild_index.setEnabled(self._merged.get("document_search_enabled") is True)
        self._refresh_footer()

    def set_daemon_state(self, state):
        """A restart is complete only when the new listener has reported its outcome."""
        self._daemon_state = state
        self._running = state not in ("crashed", "stopped")
        if state == "starting" and self._daemon_owner is not None:
            self._startup, self._restart_keys = dict(self._merged), set()
            self._daemon_owner._settings_baseline = self._startup, self._restart_keys
        self._refresh_footer()

    def _refresh_footer(self):
        state = self._daemon_state
        busy = state in ("stopping", "starting")
        text = {
            "stopping": "Stopping Jarvis…",
            "stop_failed": "Jarvis could not stop. Check Logs and try again.",
            "starting": "Starting Jarvis…",
            "unavailable": "Listening unavailable. Check Logs and restart Jarvis.",
            "crashed": "Jarvis stopped unexpectedly. Check Logs and start again.",
            "stopped": "Jarvis is stopped. Changes apply at the next start.",
        }.get(state, "Restart Jarvis to apply changes." if self._restart_keys else "Listening. No restart needed.")
        self.save_status.setText("Changes save automatically. " + text)
        self.restart.setText("Restart Jarvis" if self._running else "Start Jarvis")
        self.restart.setEnabled(not busy)
        self.restart.setVisible(busy or state in ("unavailable", "stop_failed") or
                                (bool(self._restart_keys) if self._running else self._daemon_owner is not None))

    def _activate_provider(self):
        mode = self._current("reply_mode")
        if mode == "local" or self._merged.get(f"{mode}_enabled") is True:
            self._commit({"reply_mode": mode}, "reply_mode")

    def _error(self, key, text):
        if key in self._errors:
            self._errors[key].setText(text)
            self._errors[key].setVisible(bool(text))
            self._widgets[key].setAccessibleDescription(text or self._field_by_key[key].description)
        elif text:
            QMessageBox.warning(self, "Settings", text)

    def _restore(self, key, value):
        if key not in self._field_by_key:
            return
        self._writing = True
        try:
            fm = self._field_by_key[key]
            self._set_widget_value(fm, value)
            self._display[key] = self._get_value(fm)
        finally:
            self._writing = False

    def _sync_orb(self):
        from desktop_app.orb_widget import orb_colour
        for key, value in (("orb_size", self._face.width()), ("orb_on_top", self._face.on_top),
                           ("orb_colour", orb_colour().name)):
            if self._merged.get(key) != value:
                self._merged[key] = value
                self._restore(key, value)

    def _sync_external(self):
        if self._writing or not self.isVisible():
            return
        data = _load_json(self._config_path)
        refreshed = False
        for fm in self._fields:
            key = fm.key
            if fm.field_type == "secret" or key in ("orb_size", "orb_on_top"):
                continue
            value = data.get(key, self._defaults.get(key))
            if value == self._merged.get(key):
                continue
            if key == "reply_mode" and self._current(key) != self._merged[key]:
                self._merged[key] = value
            elif not self._widgets[key].hasFocus() and self._get_value(fm) == self._display[key]:
                self._merged[key] = value
                self._restore(key, value)
            else:
                continue
            refreshed = True
        if refreshed:
            self._refresh_visibility()
            self.autopilot_status.refresh()

    def _edit(self, fm, *_):
        if self._writing:
            return
        key = fm.key
        value = self._get_value(fm)
        self._error(key, "")
        if value == self._display.get(key):
            return
        problem = validate_field(fm, value)
        if problem:
            self._error(key, problem)
            return
        if key == "orb_size":
            self._face.set_size(value)
            return
        if key == "orb_on_top":
            self._face.set_on_top(value)
            return
        if key.startswith(("smarthome_ha_", "smarthome_mqtt_")):
            self._save_connection(key)
            return
        if key == "api_base_url" and self._merged.get(key) and (
                api_connection.base_address(self._merged[key]) != api_connection.base_address(value)):
            if QMessageBox.question(
                self, "Change API provider?",
                "When you use this address, the new provider will receive your requests and everything "
                "allowed in the Custom API column of Privacy. Keep those permissions for this address?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                self._restore(key, self._merged[key])
                return
        if fm.column and (value is True or (fm.field_type == "int" and value > self._display[key])):
            if QMessageBox.question(
                self, "Share with " + PROVIDERS[fm.column] + "?",
                fm.description + "\n\nAllow this for future requests?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No
            ) != QMessageBox.StandardButton.Yes:
                self._restore(key, self._merged[key])
                return
        changes = {key: value}
        if key == f"{self._merged['reply_mode']}_enabled":
            # A saved but disallowed selection is effectively local. Allow alone must leave it local.
            changes["reply_mode"] = "local"
        self._commit(changes, key)

    def _save_connection(self, key):
        prefix = "smarthome_ha_" if key.startswith("smarthome_ha_") else "smarthome_mqtt_"
        page = self.smart_home_page
        pending = page.connection_problem(prefix)
        fields = [f for f in self._fields if f.key.startswith(prefix)]
        changes = {f.key: self._current(f.key) for f in fields if self._current(f.key) != self._display[f.key]}
        for fm in fields:
            self._error(fm.key, "")
        if pending:
            self._error(key, pending)
        elif changes and self._commit(changes, key):
            page.update_saved_connection(prefix)

    def _commit(self, changes, key):
        from desktop_app.themes import set_appearance
        updates = {k: self._defaults[k] if k in self._defaults and _is_default_value(v, self._defaults[k]) else v
                   for k, v in changes.items()}
        expected = {k: self._merged.get(k) for k in updates}
        if key == "reply_mode" and updates[key] != "local":
            expected[f"{updates[key]}_enabled"] = True
        if not update_config_values(updates, self._config_path, expected=expected, defaults=self._defaults):
            latest = _load_json(self._config_path)
            for k in changes:
                self._merged[k] = latest.get(k, self._defaults.get(k))
                self._restore(k, self._merged[k])
            self._error(key, "Could not save. Check the latest value and try again.")
            self._refresh_visibility()
            return False
        self._merged.update(updates)
        for k, v in updates.items():
            if k in self._field_by_key:
                self._display[k] = self._current(k)
                self._error(k, "")
            if needs_restart(k) and v != self._startup.get(k):
                self._restart_keys.add(k)
            else:
                self._restart_keys.discard(k)
        if "appearance" in updates:
            set_appearance(updates["appearance"])
        if "orb_colour" in updates:
            from desktop_app.orb_widget import orb_colour
            orb_colour().reload()
        self.setting_changed.emit(updates)
        self._refresh_visibility()
        if any(k.startswith(("autopilot_", "api_", "codex_", "claude_", "llm_", "ollama_"))
               or k == "reply_mode" for k in updates):
            self.autopilot_status.refresh()
        return True

    def _on_reset(self):
        if QMessageBox.question(
            self, "Reset to defaults?",
            "Reset these settings and remove configured MCP servers? This also resets sharing permissions. "
            "Connected accounts, stored keys, history and files are kept.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        changes = {f.key: self._defaults[f.key] for f in self._fields
                   if f.field_type != "secret" and f.key in self._defaults}
        changes["mcps"] = {}
        if not self._commit(changes, "reset"):
            return
        for fm in self._fields:
            if fm.key not in ("orb_size", "orb_on_top"):
                self._restore(fm.key, self._defaults.get(fm.key))
        self._mcp_configs = {}
        self._refresh_mcp_list()
        self._refresh_visibility()

    def _build_accounts_page(self) -> QWidget:
        """The connected calendars and mailboxes and the ways to add one (``accounts_page.py``)."""
        from desktop_app.accounts_page import AccountsPage
        from jarvis.accounts.manage import AccountStore
        self.accounts_page = AccountsPage(AccountStore(self._config_path), on_changed=self._on_accounts_changed)
        return self.accounts_page

    def _build_smart_home_page(self) -> QWidget:
        """The Home Assistant token, MQTT password, Test buttons and device list (``smart_home_page.py``)."""
        from desktop_app.smart_home_page import SmartHomePage
        self.smart_home_page = SmartHomePage(self._current, dict(self._merged))
        self.smart_home_page.test_passed.connect(self._save_connection)
        self.smart_home_page.devices_changed.connect(self._save_devices)
        return self.smart_home_page

    def _save_devices(self):
        values = {}
        self.smart_home_page.apply(values)
        changed = {key: list(values.get(key, [])) for key in ("smarthome_mqtt_hidden", "smarthome_confirm_devices")}
        self._commit(changed, "smarthome_enabled")

    def done(self, result: int) -> None:
        """Closing the window stops a sign-in still waiting in the browser."""
        page = getattr(self, "accounts_page", None)
        if page is not None:
            page.shutdown()
        super().done(result)

    def _on_accounts_changed(self) -> None:
        """An account was added or removed: show the calendar and email switches as the file now has them."""
        self._restart_keys.add("accounts")
        written = _load_json(self._config_path) or {}
        for key in ("calendar_enabled", "email_enabled"):
            value = written.get(key, self._defaults.get(key)) is True
            self._merged[key] = value
            self._display[key] = value
            widget = self._widgets.get(key)
            if widget is not None:
                widget.setChecked(value)
        self._refresh_visibility()

    def _build_mcp_page(self) -> QWidget:
        """Build the MCP servers management page."""
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 8, 0, 10)
        layout.setSpacing(12)

        # Header
        desc = QLabel(
            "MCP (Model Context Protocol) servers give Jarvis extra tools: "
            "file access, web search, databases, and more."
        )
        desc.setWordWrap(True)
        desc.setObjectName("body")
        layout.addWidget(desc)

        # Server list
        self._mcp_list = QListWidget()
        self._mcp_list.setMinimumHeight(115)
        self._mcp_list.setMaximumHeight(300)
        layout.addWidget(self._mcp_list)

        # Buttons
        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(6)

        add_catalogue_btn = QPushButton("Add from Catalogue")
        add_catalogue_btn.setToolTip("Pick from a list of popular MCP servers")
        add_catalogue_btn.clicked.connect(self._on_mcp_add_catalogue)
        btn_layout.addWidget(add_catalogue_btn)

        add_custom_btn = QPushButton("+ Add Custom")
        add_custom_btn.setToolTip("Manually configure an MCP server")
        add_custom_btn.clicked.connect(self._on_mcp_add_custom)
        btn_layout.addWidget(add_custom_btn)

        edit_btn = QPushButton("Edit")
        edit_btn.clicked.connect(self._on_mcp_edit)
        btn_layout.addWidget(edit_btn)

        remove_btn = QPushButton("− Remove")
        remove_btn.clicked.connect(self._on_mcp_remove)
        btn_layout.addWidget(remove_btn)

        btn_layout.addStretch()
        layout.addLayout(btn_layout)

        # Details panel for selected server
        self._mcp_detail = QLabel("")
        self._mcp_detail.setWordWrap(True)
        self._mcp_detail.setTextFormat(Qt.TextFormat.PlainText)
        self._mcp_detail.setObjectName("detail_panel")
        self._mcp_detail.setMinimumHeight(60)
        layout.addWidget(self._mcp_detail)

        self._mcp_list.currentRowChanged.connect(self._on_mcp_selection_changed)

        # Populate from current config
        self._mcp_configs: Dict[str, Dict] = dict(self._merged.get("mcps", {}) or {})
        self._refresh_mcp_list()

        layout.addStretch()
        return container

    def _refresh_mcp_list(self) -> None:
        """Refresh the MCP server list widget from the in-memory dict."""
        self._mcp_list.clear()
        for name, cfg in self._mcp_configs.items():
            catalogue_entry = CATALOGUE_BY_NAME.get(name)
            if catalogue_entry:
                display = f"{catalogue_entry.display_name}  ({name})"
            else:
                display = name
            self._mcp_list.addItem(display)
        if self._mcp_list.count() == 0:
            self._mcp_detail.setText("No MCP servers configured. Add one to extend Jarvis's capabilities.")
        else:
            self._mcp_list.setCurrentRow(0)

    def _on_mcp_selection_changed(self, row: int) -> None:
        """Update the detail panel when an MCP server is selected."""
        if row < 0 or row >= len(self._mcp_configs):
            self._mcp_detail.setText("")
            return
        name = list(self._mcp_configs.keys())[row]
        cfg = self._mcp_configs[name]
        command = cfg.get("command", "")
        count = len(cfg.get("args") or [])
        env_keys = ", ".join(cfg.get("env", {}).keys()) if cfg.get("env") else "none"
        self._mcp_detail.setText(
            f"Name: {name}\nCommand: {command}\nArguments: {count}\nEnvironment variables: {env_keys}"
        )

    def _save_servers(self):
        self._commit({"mcps": dict(self._mcp_configs)}, "mcps")
        self._mcp_configs = dict(self._merged["mcps"])
        self._refresh_mcp_list()

    def _on_mcp_add_catalogue(self) -> None:
        """Show a dialog to pick from the curated catalogue."""
        dlg = _MCPCatalogueDialog(self._mcp_configs, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            for entry, extra_env in dlg.selected_entries_with_env():
                self._mcp_configs[entry.name] = entry.to_config(extra_env=extra_env)
            self._save_servers()

    def _on_mcp_add_custom(self) -> None:
        """Show a dialog to manually add an MCP server."""
        dlg = _MCPEditDialog(parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            name, cfg = dlg.get_result()
            if name:
                self._mcp_configs[name] = cfg
                self._save_servers()

    def _on_mcp_edit(self) -> None:
        """Edit the selected MCP server."""
        row = self._mcp_list.currentRow()
        if row < 0:
            return
        name = list(self._mcp_configs.keys())[row]
        cfg = self._mcp_configs[name]
        dlg = _MCPEditDialog(name=name, config=cfg, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_name, new_cfg = dlg.get_result()
            if new_name:
                if new_name != name:
                    del self._mcp_configs[name]
                self._mcp_configs[new_name] = new_cfg
                self._save_servers()

    def _on_mcp_remove(self) -> None:
        """Remove the selected MCP server."""
        row = self._mcp_list.currentRow()
        if row < 0:
            return
        name = list(self._mcp_configs.keys())[row]
        reply = QMessageBox.question(
            self, "Remove MCP Server",
            f"Remove '{name}'?\n\nYou can always re-add it later.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            del self._mcp_configs[name]
            self._save_servers()

    # -- Value extraction ---------------------------------------------------

    def _get_value(self, fm: FieldMeta) -> Any:
        """Extract the current value from a widget."""
        w = self._widgets[fm.key]

        if fm.field_type == "bool":
            return w.isChecked()

        if fm.field_type == "int" and fm.nullable:
            if hasattr(w, '_check') and not w._check.isChecked():
                return None
            return w._spin.value()

        if fm.field_type == "int":
            return w.value()

        if fm.field_type == "float":
            return round(w.value(), 3)

        if fm.field_type in ("choice", "device"):
            val = w.currentData()
            # For sample_rate, convert back to int
            if fm.key == "sample_rate":
                try:
                    return int(val)
                except (TypeError, ValueError):
                    return 16000
            if val == "" and fm.field_type == "choice" and any(value == "" for value, _ in (fm.choices or [])):
                return ""  # an offered empty choice ("Model default", "Automatic") is a value of its own
            return val if val != "" else None

        if fm.field_type == "list":
            list_w = w._list_widget
            return [list_w.item(i).text() for i in range(list_w.count())]

        if fm.field_type == "secret":
            return None

        if fm.field_type == "text":
            return w.toPlainText().strip()

        # str
        text = w.text().strip()
        if fm.nullable and text == "":
            return None
        return text

    def _set_widget_value(self, fm: FieldMeta, value: Any) -> None:
        """Set a widget's value from a config value."""
        w = self._widgets.get(fm.key)
        if w is None:
            return

        if fm.field_type == "bool":
            w.setChecked(diagnostics.enabled(value) if fm.key == "autopilot_diagnostics" else value is True)

        elif fm.field_type == "int" and fm.nullable:
            has_val = value is not None
            w._check.setChecked(has_val)
            w._spin.setEnabled(has_val)
            try:
                w._spin.setValue(int(value) if has_val else 0)
            except (TypeError, ValueError):
                w._spin.setValue(0)

        elif fm.field_type == "int":
            try:
                w.setValue(int(value) if value is not None else 0)
            except (TypeError, ValueError):
                w.setValue(0)

        elif fm.field_type == "float":
            try:
                w.setValue(float(value) if value is not None else 0.0)
            except (TypeError, ValueError):
                w.setValue(0.0)

        elif fm.field_type in ("choice", "device"):
            cur_str = str(value) if value not in (None, "") else ""
            idx = w.findData(cur_str)
            if idx < 0 and cur_str:
                listed = [(str(w.itemData(i) or ""), w.itemText(i)) for i in range(w.count())]
                label = _saved_device_label(cur_str, listed) if fm.field_type == "device" else cur_str
                w.addItem(label, cur_str)
                idx = w.count() - 1
            if idx >= 0:
                w.setCurrentIndex(idx)

        elif fm.field_type == "secret":
            # Reset clears typed input only; stored keys are removed with Remove.
            w._refresh()

        elif fm.field_type == "list":
            list_w = w._list_widget
            list_w.clear()
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, str) and item.strip():
                        list_w.addItem(item.strip())

        elif fm.field_type == "text":
            w.setPlainText(str(value) if value not in (None, "") else "")

        else:  # str
            w.setText(str(value) if value not in (None, "") else "")


# ---------------------------------------------------------------------------
# MCP dialogue windows
# ---------------------------------------------------------------------------

class _MCPCatalogueDialog(QDialog):
    """Dialog for picking MCP servers from the curated catalogue."""

    def __init__(self, existing: Dict[str, Dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle("MCP Server Catalogue")
        self.setMinimumSize(480, 420)
        apply_theme(self)

        self._existing = existing
        self._checkboxes: Dict[str, QCheckBox] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        heading, _, _ = window_heading("Server Catalogue", "Select MCP servers to add. Already-configured servers are shown as checked.")
        layout.addWidget(heading)
        layout.addWidget(divider())

        # Node.js availability warning
        node_warning = QLabel(
            "<b>Node.js not found.</b> Most MCP servers require Node.js. "
            f"{link('https://nodejs.org/', 'Download Node.js')} "
            "and restart Jarvis to use them."
        )
        node_warning.setOpenExternalLinks(True)
        node_warning.setWordWrap(True)
        node_warning.setObjectName("notice_error")
        node_warning.setVisible(not self._is_node_available())
        layout.addWidget(node_warning)

        # Scrollable list of catalogue entries
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        inner = QWidget()
        inner_layout = QVBoxLayout(inner)
        inner_layout.setSpacing(8)

        for entry in CATALOGUE:
            card = QFrame()
            card.setObjectName("card")
            card_layout = QHBoxLayout(card)
            card_layout.setContentsMargins(0, 0, 0, 0)
            card_layout.setSpacing(12)

            cb = QCheckBox()
            already_added = entry.name in existing
            cb.setChecked(already_added)
            if already_added:
                cb.setEnabled(False)
                cb.setToolTip("Already configured")
            self._checkboxes[entry.name] = cb
            card_layout.addWidget(cb)

            text_layout = QVBoxLayout()
            text_layout.setSpacing(2)

            name_label = QLabel(entry.display_name)
            name_label.setObjectName("heading")
            text_layout.addWidget(name_label)

            desc_label = QLabel(entry.description)
            desc_label.setWordWrap(True)
            desc_label.setObjectName("muted")
            text_layout.addWidget(desc_label)

            if entry.needs_api_key:
                key_label = QLabel(f"Requires {entry.api_key_env_var}")
                key_label.setObjectName("accent_hint")
                text_layout.addWidget(key_label)

            card_layout.addLayout(text_layout, 1)
            inner_layout.addWidget(card)

        inner_layout.addStretch()
        scroll.setWidget(inner)
        layout.addWidget(scroll, 1)

        # Buttons
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)
        add_btn = QPushButton("Add Selected")
        add_btn.setObjectName("primary")
        add_btn.clicked.connect(self._on_add)
        btn_layout.addWidget(add_btn)
        layout.addLayout(btn_layout)

    def _on_add(self) -> None:
        """Prompt for API keys if needed, then accept."""
        self._collected_env: Dict[str, Dict[str, str]] = {}
        for entry in self._selected_new_entries():
            if entry.needs_api_key and entry.api_key_env_var:
                key, ok = QInputDialog.getText(
                    self,
                    f"{entry.display_name} API Key",
                    f"Enter your {entry.api_key_env_var}:\n"
                    f"({entry.api_key_hint or ''})",
                    QLineEdit.EchoMode.Password,
                )
                if ok and key.strip():
                    self._collected_env[entry.name] = {entry.api_key_env_var: key.strip()}
                else:
                    # User cancelled key entry: skip this entry
                    self._checkboxes[entry.name].setChecked(False)
                    continue
        self.accept()

    @staticmethod
    def _is_node_available() -> bool:
        """Check if Node.js (npx) is available on the system."""
        try:
            from jarvis.tools.external.mcp_client import _resolve_command
            _resolve_command("npx")
            return True
        except (FileNotFoundError, Exception):
            return False

    def _selected_new_entries(self) -> List[MCPEntry]:
        """Return catalogue entries the user selected (excluding already-configured)."""
        result = []
        for name, cb in self._checkboxes.items():
            if cb.isChecked() and cb.isEnabled():
                result.append(CATALOGUE_BY_NAME[name])
        return result

    def selected_entries_with_env(self) -> List[tuple]:
        """Return list of (MCPEntry, extra_env_dict) for each selected entry."""
        collected = getattr(self, "_collected_env", {})
        return [
            (entry, collected.get(entry.name, {}))
            for entry in self._selected_new_entries()
        ]


class _MCPEditDialog(QDialog):
    """Dialog for adding or editing a single MCP server configuration."""

    def __init__(self, name: str = "", config: Optional[Dict] = None, parent=None):
        super().__init__(parent)
        self._is_edit = bool(name)
        self.setWindowTitle("Edit MCP Server" if self._is_edit else "Add Custom MCP Server")
        self.setMinimumSize(480, 360)
        self.resize(600, 480)
        apply_theme(self)

        config = config or {}
        self._original = dict(config)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        heading, _, _ = window_heading("Edit Server" if self._is_edit else "Add Custom Server")
        layout.addWidget(heading)
        layout.addWidget(divider())

        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self._name_edit = QLineEdit(name)
        self._name_edit.setPlaceholderText("e.g. filesystem, my-server")
        if self._is_edit:
            self._name_edit.setEnabled(False)
        form.addRow("Name", self._name_edit)

        self._command_edit = QLineEdit(str(config.get("command", "")))
        self._command_edit.setPlaceholderText("e.g. npx, node, python")
        form.addRow("Command", self._command_edit)

        layout.addLayout(form)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        rows = QVBoxLayout(content)
        self._args = []
        self._env = []
        for label, empty_key, values in (
            ("Add argument", None, [(arg, None) for arg in config.get("args") or []]),
            ("Add variable", "", [(v, k) for k, v in (config.get("env") or {}).items()]),
        ):
            section = QVBoxLayout()
            rows.addLayout(section)
            for value, key in values:
                self._add_row(section, value, key)
            add = QPushButton(label)
            add.setAutoDefault(False)
            add.clicked.connect(partial(self._add_row, section, "", empty_key))
            rows.addWidget(add)
        rows.addStretch()
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        layout.addWidget(QLabel("Values are hidden here but stored in plain text in config.json."))

        # Buttons
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)
        save_btn = QPushButton("Save")
        save_btn.setObjectName("primary")
        save_btn.clicked.connect(self._on_save)
        btn_layout.addWidget(save_btn)
        layout.addLayout(btn_layout)

    def _add_row(self, section, value, key):
        row = QWidget()
        fields = QHBoxLayout(row)
        fields.setContentsMargins(0, 0, 0, 0)
        edit = QLineEdit()
        edit.setEchoMode(QLineEdit.EchoMode.Password)
        edit.setMaxLength(max(edit.maxLength(), len(str(value)) * 2))
        edit.setText(str(value))
        if key is None:
            edit.setPlaceholderText("Argument")
            collection, item = self._args, edit
        else:
            name = QLineEdit(key)
            name.setPlaceholderText("Variable name")
            fields.addWidget(name, 1)
            edit.setPlaceholderText("Value")
            collection, item = self._env, (name, edit)
        collection.append(item)
        fields.addWidget(edit, 2)

        def reveal(checked):
            edit.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
            show.setText("Hide" if checked else "Show")

        def remove_row():
            collection.remove(item)
            section.removeWidget(row)
            row.hide()
            row.deleteLater()

        show = QPushButton("Show")
        show.setCheckable(True)
        show.toggled.connect(reveal)
        remove = QPushButton("Remove")
        remove.clicked.connect(remove_row)
        for button in (show, remove):
            button.setAutoDefault(False)
            fields.addWidget(button)
        section.addWidget(row)

    def _on_save(self) -> None:
        name = self._name_edit.text().strip()
        command = self._command_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "Missing Name", "Please enter a server name.")
            return
        if not command:
            QMessageBox.warning(self, "Missing Command", "Please enter a command.")
            return
        keys = [field.text() for field, _ in self._env]
        if any(not key.strip() or "=" in key for key in keys) or len(keys) != len(set(keys)):
            QMessageBox.warning(self, "Environment variables", "Use unique variable names without equals signs.")
            return
        self.accept()

    def get_result(self) -> tuple:
        """Keep the original schema, including absent fields and unrecognised options."""
        name = self._name_edit.text()
        cfg = dict(self._original) if self._is_edit else {"transport": "stdio", "args": []}
        cfg["command"] = self._command_edit.text()
        args = [field.text() for field in self._args]
        if args != [str(a) for a in cfg.get("args") or []]:
            cfg["args"] = args
        env = {k.text(): v.text() for k, v in self._env}
        if env != {k: str(v) for k, v in (cfg.get("env") or {}).items()}:
            cfg["env"] = env
        return name if self._is_edit else name.strip(), cfg
