"""Configured whole-utterance stop phrases shared by voice and typed requests."""
import re


def stop_commands(cfg) -> list:
    commands = getattr(cfg, "stop_commands", None)
    if isinstance(commands, (list, tuple)) and commands:
        return [str(command).lower() for command in commands if str(command).strip()]
    from ..config import get_default_config
    return list(get_default_config()["stop_commands"])


def without_phrases(text: str, phrases: list) -> str:
    for phrase in phrases:
        text = re.sub(rf"(?<!\w){re.escape(phrase)}(?!\w)", " ", text)
    return text


def is_bare_stop(text: str, cfg) -> bool:
    return bool(re.search(r"\w", text) and not re.search(r"\w", without_phrases(text, stop_commands(cfg))))
