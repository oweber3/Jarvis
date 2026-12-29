"""Content-free daemon milestones consumed by the desktop tray."""
from enum import StrEnum
import os
import sys

from jarvis.debug import debug_log


PREFIX = "__DESKTOP_EVENT__:"


class DesktopEvent(StrEnum):
    MICROPHONE_UNAVAILABLE = "microphone_unavailable"
    SPEECH_UNAVAILABLE = "speech_unavailable"
    LISTENER_EXITED = "listener_exited"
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


def emit(event: DesktopEvent) -> None:
    """Send one fixed code on the desktop-owned output stream, when present."""
    if os.environ.get("JARVIS_STDIN_IPC") != "1" and not getattr(sys, "frozen", False):
        return
    try:
        sys.stdout.write(f"{PREFIX}{event.value}\n")
        sys.stdout.flush()
    except Exception as exc:
        debug_log(f"desktop event skipped: {type(exc).__name__}", "jarvis")
