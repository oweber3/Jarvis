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


_CREDENTIAL = (r"(?:pass(?:word)?|secret|token|apikey|api_key|"
               r"(?:refresh|access|id|oauth)_?token|session(?:_?id)?|sid)")

# Deterministic structural scrub patterns. Order matters: specific
# vendor-shaped tokens are matched before generic catches so the more
# informative label wins (e.g. "[REDACTED_AWS_KEY]" beats "[REDACTED_HEX]").
_REDACTION_RULES: list[tuple[re.Pattern[str], Any]] = [
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", re.IGNORECASE), "[REDACTED_EMAIL]"),
    (re.compile(r"\b(?:\d[ -]*?){13,19}\b"), _card_or_kept),
    # Vendor-specific access keys (bare, no surrounding keyword required).
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b"), "[REDACTED_STRIPE_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"), "[REDACTED_OPENAI_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), "[REDACTED_GOOG_KEY]"),
    # Authorisation headers — Bearer/Basic carry credentials in line.
    (re.compile(r"Authorization:\s*Bearer\s+\S+", re.IGNORECASE), "Authorization: Bearer [REDACTED]"),
    (re.compile(r"Authorization:\s*Basic\s+[A-Za-z0-9+/=]+", re.IGNORECASE), "Authorization: Basic [REDACTED]"),
    # Generic prefix catch — left after the vendor-specific rules so
    # newer formats like gh[pousr]_ get a precise label first.
    (re.compile(r"\b(AWS|GH|GCP|AZURE|xox[abpcr]-)[A-Za-z0-9_\-]{10,}\b", re.IGNORECASE), "[REDACTED_TOKEN]"),
    (re.compile(r"\b(?:eyJ[0-9A-Za-z._\-]+)\b"), "[REDACTED_JWT]"),
    # Keyword-anchored credentials. Covers refresh/access/oauth/session
    # variants in addition to the original pass/secret/token/apikey set.
    (re.compile(
        rf"\b({_CREDENTIAL})\s*[:=]\s*\S+\b",
        re.IGNORECASE,
    ), r"\1=[REDACTED]"),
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


def redact(text: str, max_len: int = 8000) -> str:
    scrubbed = text
    for pattern, repl in _REDACTION_RULES:
        scrubbed = pattern.sub(repl, scrubbed)
    scrubbed = " ".join(scrubbed.split())
    if len(scrubbed) > max_len:
        scrubbed = scrubbed[:max_len]
    return scrubbed


def scrub_secrets(text: str) -> str:
    """Apply the structural scrub rules without whitespace collapse or length cap.

    Use for structured content (tool output, multi-line payloads) where
    preserving newlines matters but tokens/emails/etc. must still be masked.
    """
    scrubbed = text
    for pattern, repl in _REDACTION_RULES:
        scrubbed = pattern.sub(repl, scrubbed)
    return scrubbed
