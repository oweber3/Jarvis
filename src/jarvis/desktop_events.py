"""Content-free daemon milestones consumed by the desktop tray."""
from enum import StrEnum
import os
import sys

from jarvis.debug import debug_log


PREFIX = "__DESKTOP_EVENT__:"


class DesktopEvent(StrEnum):
    WAITING_LOCAL = "waiting_local"
    WAITING_CODEX = "waiting_codex"
    WAITING_CLAUDE = "waiting_claude"
    WAITING_API = "waiting_api"
    WAITING_QUEUE = "waiting_queue"
    WAITING_VOICE = "waiting_voice"
    WAITING_SPEECH = "waiting_speech"
    WAITING_INTENT = "waiting_intent"
    REPLY_TIMEOUT = "reply_timeout"
    DETECTOR_FALLBACK = "detector_fallback"
    SPEAKER_UNAVAILABLE = "speaker_unavailable"
    MICROPHONE_UNAVAILABLE = "microphone_unavailable"
    SPEECH_UNAVAILABLE = "speech_unavailable"
    LISTENER_EXITED = "listener_exited"
    LISTENER_HEARING = "listener_hearing"
    LISTENER_READY = "listener_ready"
    WHISPER_PREPARING = "whisper_preparing"
    WHISPER_READY = "whisper_ready"
    PIPER_DOWNLOAD_READY = "piper_download_ready"
    PIPER_DOWNLOAD_FAILED = "piper_download_failed"
    PIPER_RENDERING = "piper_rendering"
    PIPER_AUDIO_READY = "piper_audio_ready"
    KOKORO_DOWNLOAD_READY = "kokoro_download_ready"
    KOKORO_DOWNLOAD_FAILED = "kokoro_download_failed"
    CHATTERBOX_PREPARING = "chatterbox_preparing"
    CHATTERBOX_READY = "chatterbox_ready"
    CHATTERBOX_UNAVAILABLE = "chatterbox_unavailable"


VOICE_MESSAGES = {
    DesktopEvent.WAITING_LOCAL: "I'm waiting for the local reply.",
    DesktopEvent.WAITING_CODEX: "I'm waiting for Codex.",
    DesktopEvent.WAITING_CLAUDE: "I'm waiting for Claude.",
    DesktopEvent.WAITING_API: "I'm waiting for the API provider.",
    DesktopEvent.WAITING_QUEUE: "I'm waiting for the previous request to finish.",
    DesktopEvent.WAITING_VOICE: "I'm preparing the voice output.",
    DesktopEvent.WAITING_SPEECH: "I'm still listening for the end of your request.",
    DesktopEvent.WAITING_INTENT: "I'm checking the request with the local model.",
    DesktopEvent.REPLY_TIMEOUT: "That took too long. I couldn't finish the request. Check what ran before trying again.",
}


def emit(event: DesktopEvent) -> None:
    """Send one fixed code on the desktop-owned output stream, when present."""
    if os.environ.get("JARVIS_STDIN_IPC") != "1" and not getattr(sys, "frozen", False):
        return
    try:
        sys.stdout.write(f"{PREFIX}{event.value}\n")
        sys.stdout.flush()
    except Exception as exc:
        debug_log(f"desktop event skipped: {type(exc).__name__}", "jarvis")
