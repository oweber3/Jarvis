"""Debug logging utilities for Jarvis."""
import os
import sys


def _is_debug_enabled() -> bool:
    """Read the voice_debug flag from its documented environment variable without reloading settings."""
    return os.environ.get("JARVIS_VOICE_DEBUG", "0") == "1"


def debug_log(message: str, category: str = "debug") -> None:
    """Unified debug logging function for Jarvis.

    Args:
        message: The debug message to log
        category: The log category (e.g., "debug", "voice", "echo", "tts", etc.)
    """
    if not _is_debug_enabled():
        return
    try:
        print(f"[{category:^10}] {message}", file=sys.stderr)
    except Exception:
        pass
