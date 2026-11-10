"""Match a path a model retyped from a tool result back to the one existing item it names.

Two things change a path on its way through a model: punctuation retyped in another form (``’`` as
``'``) and redaction, which replaces things such as long hexadecimal codes in file names with
placeholders (``[REDACTED_HEX]``) before any tool result reaches a model. Each missing component is
compared with the entries of its folder after the same punctuation folding, and, when it holds a
placeholder, with each entry's name as redaction would show it. Only a single matching entry is
accepted, so nothing is ever guessed. Local only: nothing here is logged or sent anywhere.
"""
from pathlib import Path
from typing import Optional, Union

from ..utils.redact import redact

# Typographic forms a model may retype as their plain equivalent, or the other way round.
_PUNCTUATION_FOLD = str.maketrans({
    '‘': "'", '’': "'", '‚': "'", '‛': "'", '′': "'", '`': "'", '´': "'",
    '“': '"', '”': '"', '„': '"', '‟': '"', '″': '"',
    '‐': '-', '‑': '-', '‒': '-', '–': '-', '—': '-', '―': '-', '−': '-',
})

_PLACEHOLDER = '[REDACTED'


def _fold(name: str) -> str:
    """Only the punctuation forms change; ``lower`` stands in for case-insensitive names and, unlike
    ``casefold`` or NFKC, never turns one letter or digit into another (``ß``, ``²``, ligatures)."""
    return name.translate(_PUNCTUATION_FOLD).lower()


def _matches(entry: str, wanted: str, redacted: bool) -> bool:
    if _fold(entry) == wanted:
        return True
    return redacted and _fold(redact(entry)) == wanted


def existing_variant(path: Union[str, Path]) -> Optional[Path]:
    """The existing item ``path`` names, allowing retyped punctuation and redaction placeholders in its
    components, or ``None``. Only absolute paths are matched; each missing component must equal exactly
    one entry of its folder."""
    path = Path(path)
    if not path.is_absolute():
        return None
    return _variant(path)


def _variant(path: Path) -> Optional[Path]:
    try:
        if path.exists():
            return path
    except OSError:
        return None
    parent = path.parent
    if parent == path:
        return None
    parent = _variant(parent)
    if parent is None or not parent.is_dir():
        return None
    wanted = _fold(path.name)
    redacted = _PLACEHOLDER in path.name
    try:
        found = [entry for entry in parent.iterdir() if _matches(entry.name, wanted, redacted)]
    except OSError:
        return None
    return found[0] if len(found) == 1 else None
