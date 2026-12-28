"""Wake word detection and removal."""

from typing import List
import re
import difflib

from ..debug import debug_log


def _names(wake_word: str, aliases: List[str]) -> set:
    """The wake word and its aliases, without blank entries (a blank name would match any text)."""
    return {name for name in [wake_word, *(aliases or [])] if isinstance(name, str) and name.strip()}


def is_wake_word_detected(text_lower: str, wake_word: str, aliases: List[str], fuzzy_ratio: float = 0.78) -> bool:
    """
    Check if text contains wake word using exact and fuzzy matching.
    
    Args:
        text_lower: Lowercase text to check
        wake_word: Primary wake word
        aliases: List of wake word aliases
        fuzzy_ratio: Threshold for fuzzy matching (0.0-1.0)
    
    Returns:
        True if wake word detected
    """
    if not text_lower or not text_lower.strip():
        return False

    # Combine wake word and aliases. A blank name would match every utterance, so it never counts.
    all_aliases = _names(wake_word, aliases)
    if not all_aliases:
        return False

    # Match complete names, including configured multi-word aliases.
    for alias in all_aliases:
        if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", text_lower):
            return True
    
    # Fuzzy matching for close variations
    try:
        heard_tokens = [t.strip(".,!?;:()[]{}\"'`).-_/") for t in text_lower.split() if t.strip()]
        for token in heard_tokens:
            for alias in all_aliases:
                ratio = difflib.SequenceMatcher(a=alias, b=token).ratio()
                if ratio >= fuzzy_ratio:
                    debug_log(f"wake word fuzzy match (ratio: {ratio:.3f})", "wake")
                    return True
    except Exception:
        pass
    
    return False


def extract_query_after_wake(text_lower: str, wake_word: str, aliases: List[str]) -> str:
    """
    Extract the query portion after removing wake word.
    
    Args:
        text_lower: Lowercase text containing wake word
        wake_word: Primary wake word
        aliases: List of wake word aliases
    
    Returns:
        Query text with wake word removed
    """
    if not text_lower:
        return ""
    
    all_aliases = _names(wake_word, aliases)
    fragment = text_lower
    
    # Remove all aliases from the text
    for alias in sorted(all_aliases, key=len, reverse=True):
        fragment = re.sub(rf"(?<!\w){re.escape(alias)}(?!\w)", " ", fragment)
    
    # Clean up punctuation that might be left after wake word removal
    fragment = fragment.strip().lstrip(",.!?;:")
    fragment = fragment.strip()
    
    return fragment if fragment else ""


def is_bare_wake_word(text_lower: str, wake_word: str, aliases: List[str]) -> bool:
    """True when the utterance is the wake word and nothing else but punctuation."""
    if not text_lower or not is_wake_word_detected(text_lower, wake_word, aliases):
        return False
    remainder = extract_query_after_wake(text_lower, wake_word, aliases)
    return not re.search(r"\w", remainder, re.UNICODE)
