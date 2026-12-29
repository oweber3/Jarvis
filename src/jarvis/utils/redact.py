from __future__ import annotations
import re
from typing import Any


def _card_or_kept(match: re.Match[str]) -> str:
    """A digit run is a card number only when it passes the Luhn checksum every card number carries, so
    dates, times and order numbers (``Screenshot 2026-10-05 141207.png``) stay readable."""
    digits = [int(char) for char in match.group() if char.isdigit()]
    total = 0
    for position, digit in enumerate(reversed(digits)):
        if position % 2:
            digit = digit * 2 - 9 if digit > 4 else digit * 2
        total += digit
    return "[REDACTED_CARD]" if total % 10 == 0 else match.group()


_CREDENTIAL_CORE = (
    r"(?:pass(?:word)?|secret(?:[-_]access[-_]key|[-_]key)?|"
    r"(?:(?:refresh|access|id|oauth)[-_]?)?token|api[-_]?key|"
    r"session(?:[-_]?id)?|sid|private[-_]?key|access[-_]?key)"
)
# The prefix is bounded: a match may start at every hyphen, so an open-ended one takes quadratic time.
_CREDENTIAL = rf"(?:[A-Za-z0-9][A-Za-z0-9_\-]{{0,80}}[_-])?{_CREDENTIAL_CORE}"

_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,}", re.IGNORECASE)

# Deterministic structural scrub patterns. Order matters: specific
# vendor-shaped tokens are matched before generic catches so the more
# informative label wins (e.g. "[REDACTED_AWS_KEY]" beats "[REDACTED_HEX]").
_REDACTION_RULES: list[tuple[re.Pattern[str], Any]] = [
    (_EMAIL_PATTERN, "[REDACTED_EMAIL]"),
    (re.compile(r"\b(?:\d[ -]*?){13,19}\b"), _card_or_kept),
    # Vendor-specific access keys (bare, no surrounding keyword required).
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b"), "[REDACTED_STRIPE_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_ANTHROPIC_KEY]"),
    (re.compile(r"\bsk-(?:(?:proj|svcacct|admin|None)-[A-Za-z0-9_\-]{16,}|[A-Za-z0-9_\-]{32,})\b"),
     "[REDACTED_OPENAI_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), "[REDACTED_GOOG_KEY]"),
    # Authorisation headers — Bearer/Basic carry credentials in line.
    (re.compile(r"Authorization:\s*Bearer\s+\S+", re.IGNORECASE), "Authorization: Bearer [REDACTED]"),
    (re.compile(r"Authorization:\s*Basic\s+[A-Za-z0-9+/=]+", re.IGNORECASE), "Authorization: Basic [REDACTED]"),
    (re.compile(r"\b(?:eyJ[0-9A-Za-z._\-]+)\b"), "[REDACTED_JWT]"),
    # Keyword-anchored credentials (including prefixed forms like OPENAI_API_KEY=).
    # Placed before generic prefix catches so variable names are kept and values masked.
    # Already-masked vendor tokens keep their specific label.
    (re.compile(
        rf"\b({_CREDENTIAL})\s*[:=]\s*(?!\[REDACTED_[A-Z_]+\](?:\s|$))\S+",
        re.IGNORECASE,
    ), r"\1=[REDACTED]"),
    # Generic prefix catch — requires a separator after AWS/GH/GCP/AZURE so
    # ordinary words such as "ghostbusters" are left alone.
    (re.compile(r"\b(?:(?:AWS|GH|GCP|AZURE)[_\-]|xox[abpcr]-)[A-Za-z0-9_\-]{10,}\b(?!\s*[:=])",
                re.IGNORECASE), "[REDACTED_TOKEN]"),
    (re.compile(r"\b[0-9A-Fa-f]{32,}\b"), "[REDACTED_HEX]"),
    (re.compile(r"\b\d{6}\b(?=.*(otp|2fa|code))", re.IGNORECASE), "[REDACTED_OTP]"),
    # The same keywords directly ahead of the code: "OTP 482913", "code: 482913", "code is 482913".
    # A bare "code" needs the "is", ":" or "=" so "pin code 560001" stays readable.
    (re.compile(r"\b((?:otp|2fa)\s*(?:is\s*|[:=]\s*)?|code\s*(?:is\s*|[:=]\s*))\d{6}\b", re.IGNORECASE),
     r"\1[REDACTED_OTP]"),
]


# The start of a match that later text could complete, for the rules above that reach across whitespace.
_OPEN_END = re.compile(
    rf"(?:\b{_CREDENTIAL}\s*[:=]?|authorization:(?:\s*(?:bearer|basic))?"
    r"|(?:otp|2fa|code)\s*(?:is|[:=])?)\s*$", re.IGNORECASE)
# The same, where the value itself has begun and only whitespace ends it.
_OPEN_VALUE = re.compile(
    rf"(?:\b{_CREDENTIAL}\s*[:=]|authorization:\s*(?:bearer|basic)\s)\s*\S*$", re.IGNORECASE)
_SIX_DIGITS = re.compile(r"\b\d{6}\b")


def can_split(before: str, following: str) -> bool:
    """Whether scrubbing ``before`` now and the rest of a text later gives the same result as scrubbing it whole.

    ``before`` starts where the last split was made and ``following`` is what has arrived after it, which more
    text may still extend. A split is only ever allowed next to whitespace or a character no rule matches (a
    sentence mark such as ``。``), so a key, an address or a card number is never cut in two. What remains are
    the rules that span whitespace. Keep this in step with ``_REDACTION_RULES``.
    """
    if _OPEN_END.search(before):
        return False
    if not following[:1].isspace() and _OPEN_VALUE.search(before):
        return False
    # Six digits become a one-time code when the word follows anywhere on the same line.
    return following[:1] == "\n" or not _SIX_DIGITS.search(before.rsplit("\n", 1)[-1])


def _apply_rules(text: str) -> str:
    scrubbed = text
    for pattern, repl in _REDACTION_RULES:
        if pattern is _EMAIL_PATTERN and "@" not in scrubbed:
            continue
        scrubbed = pattern.sub(repl, scrubbed)
    return scrubbed


def redact(text: str, max_len: int = 8000) -> str:
    scrubbed = _apply_rules(text)
    scrubbed = " ".join(scrubbed.split())
    if len(scrubbed) > max_len:
        scrubbed = scrubbed[:max_len]
    return scrubbed


def scrub_secrets(text: str) -> str:
    """Apply the structural scrub rules without whitespace collapse or length cap.

    Use for structured content (tool output, multi-line payloads) where
    preserving newlines matters but tokens/emails/etc. must still be masked.
    """
    return _apply_rules(text)
