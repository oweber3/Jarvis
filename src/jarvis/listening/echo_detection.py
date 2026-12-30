"""Echo detection and suppression logic for preventing TTS feedback."""

import time
from dataclasses import dataclass, replace
from typing import Callable, Optional, List, Sequence
import re

from ..debug import debug_log

from rapidfuzz import fuzz


@dataclass(frozen=True)
class Playback:
    """Immutable acoustic reference shared with the microphone callback."""
    start: float
    text: str
    private: bool
    finish: float = 0.


class EchoDetector:
    """Handles echo detection to prevent TTS feedback loops."""
    
    def __init__(self, echo_tolerance: float = 0.3, energy_spike_threshold: float = 2.0):
        """
        Initialize echo detector.
        
        Args:
            echo_tolerance: Time window after TTS for echo detection (seconds)
            energy_spike_threshold: Energy multiplier to distinguish real input from echo
        """
        self.echo_tolerance = echo_tolerance
        self.energy_spike_threshold = energy_spike_threshold
        
        self.playback: Optional[Playback] = None
        # TTS tracking
        self._tts_start_time: float = 0.0
        self._last_tts_finish_time: float = 0.0
        self._last_tts_text: str = ""
        self._tts_energy_baseline: float = 0.0
        self._tts_exact_duration: Optional[float] = None  # Exact audio duration from Piper
        # When each sentence of a reply spoken sentence by sentence began to play, and its text.
        self._tts_timeline: Optional[Callable[[], Sequence[tuple[float, str]]]] = None
        # Acceptance policy — shared threshold for any salvage decision:
        # the minimum word count required both for the overlapped prefix and
        # for the non-echo remainder we keep. 3 is low enough to admit short
        # natural follow-ups ("tell me more please") while high enough to
        # reject Whisper's echo-tail hallucinations ("…regions like Steneti").
        self.min_salvage_words: int = 3
        # Backwards-compat alias — older callers used the overlap name.
        self._min_overlap_accept_words: int = self.min_salvage_words
        
        # Utterance timing
        self._utterance_start_time: float = 0.0
        self._utterance_end_time: float = 0.0
    
    def track_tts_start(self, tts_text: str, baseline_energy: float = 0.0045,
                        exact_duration: Optional[float] = None, *, private: bool = False) -> None:
        """
        Track when TTS starts speaking.

        Args:
            tts_text: Text being spoken by TTS
            baseline_energy: Current audio energy baseline
            exact_duration: Exact audio duration in seconds (from Piper synthesis)
        """
        self._tts_start_time = time.time()
        self._last_tts_finish_time = 0.0
        self._last_tts_text = tts_text.lower().strip()
        self._tts_energy_baseline = baseline_energy
        self._tts_exact_duration = exact_duration
        self._tts_timeline = None
        self.playback = Playback(self._tts_start_time, self._last_tts_text, private)

        duration_info = f", exact_duration={exact_duration:.2f}s" if exact_duration else ""
        debug_log(f"TTS started, text_len={len(tts_text)}, baseline_energy={baseline_energy:.4f}{duration_info}", "echo")
    
    def track_tts_sentence(self, sentence: str) -> None:
        """Another sentence of the reply being spoken. The reply keeps its start time."""
        self._last_tts_text = f"{self._last_tts_text} {sentence.lower().strip()}".strip()
        if self.playback:
            self.playback = replace(self.playback, text=self._last_tts_text)

    def track_tts_timeline(self, timeline: Callable[[], Sequence[tuple[float, str]]]) -> None:
        """Locate echoes by when each sentence began to play, since such a reply can pause between them."""
        self._tts_timeline = timeline

    def _spoken_word_index(self, utterance_start_time: float, words_per_sec: float) -> int:
        """The word of the reply Jarvis had probably reached, less the echo tolerance."""
        start, before, limit = self._tts_start_time, 0, None
        for began, sentence in (self._tts_timeline() if self._tts_timeline is not None else ()):
            if began > utterance_start_time:
                break
            if limit is not None:
                before += limit
            start, limit = began, len(sentence.split())
        reached = int(max(0, utterance_start_time - start - self.echo_tolerance) * words_per_sec)
        return before + (reached if limit is None else min(reached, limit))

    def track_tts_finish(self) -> None:
        """Track when TTS finishes speaking."""
        if not self.playback or self.playback.finish:
            return
        self._last_tts_finish_time = time.time()
        self.playback = replace(self.playback, finish=self._last_tts_finish_time)
        debug_log("TTS finished", "echo")
    
    def track_utterance_timing(self, start_time: float, end_time: float) -> None:
        """
        Track timing of user utterance.
        
        Args:
            start_time: When user started speaking
            end_time: When user finished speaking
        """
        self._utterance_start_time = start_time
        self._utterance_end_time = end_time
    
    def _normalize_for_comparison(self, text: str) -> str:
        """
        Normalize text for echo comparison.

        Handles differences between TTS text and how Whisper transcribes it:
        - Degree symbols: 9°C → 9 degrees celsius
        - Common TTS pronunciation variations
        """
        normalized = text.lower().strip()

        # Normalize degree symbols - TTS says "9 degrees celsius" for "9°C"
        # Handle patterns like "9°c", "9°C", "9° C", etc.
        normalized = re.sub(r'(\d+)\s*°\s*c\b', r'\1 degrees celsius', normalized)
        normalized = re.sub(r'(\d+)\s*°\s*f\b', r'\1 degrees fahrenheit', normalized)
        normalized = re.sub(r'(\d+)\s*°', r'\1 degrees', normalized)  # Generic degree

        # Remove parentheses (TTS often reads "48°F (9°C)" as separate parts)
        normalized = re.sub(r'\(([^)]+)\)', r'\1', normalized)

        return normalized

    def _check_text_similarity(self, heard_text: str, tts_text: str, threshold: int = 85) -> bool:
        """
        Check if heard text is similar to TTS text using fuzzy matching.

        Args:
            heard_text: Text heard from audio
            tts_text: Text that was spoken by TTS
            threshold: Similarity threshold (0-100). Higher = stricter matching.
                      Use 85 for normal mode, 92 for hot window mode.

        Returns:
            True if texts are similar (likely echo)
        """
        if not heard_text or not tts_text:
            return False

        # Normalize both texts to handle TTS/Whisper differences
        heard_lower = self._normalize_for_comparison(heard_text)
        tts_lower = self._normalize_for_comparison(tts_text)

        # Use rapidfuzz for robust matching.
        # partial_ratio is excellent for finding echoes which are often substrings.
        # token_set_ratio is good at handling ASR errors where some words might be wrong.
        partial_score = fuzz.partial_ratio(heard_lower, tts_lower)
        token_set_score = fuzz.token_set_ratio(heard_lower, tts_lower)

        # We take the higher of the two scores.
        best_score = max(partial_score, token_set_score)

        is_similar = best_score >= threshold

        if is_similar:
            debug_log(f"text similarity match: score={best_score:.1f} (threshold={threshold})", "echo")

        return is_similar
    
    def _tts_window(self, tts_rate: float, utterance_start_time: float, heard_word_count: int):
        """Where TTS likely was when an utterance started.

        Returns ``(tts_words, words_per_sec, time_offset, start_idx, end_idx)``
        for the words Jarvis was probably saying, or None without TTS timing.
        """
        if not (self._tts_start_time > 0 and utterance_start_time > 0):
            return None
        tts_words = self._last_tts_text.split()
        if not tts_words:
            return None

        time_offset = utterance_start_time - self._tts_start_time

        # Use exact duration from Piper if available, otherwise estimate from WPM
        if self._tts_exact_duration and self._tts_exact_duration > 0:
            words_per_sec = len(tts_words) / self._tts_exact_duration
        else:
            words_per_sec = tts_rate / 60.0

        estimated_word_index = self._spoken_word_index(utterance_start_time, words_per_sec)

        # The window must be large enough to account for transcription errors
        # and the length of the heard text itself; round() plus a base tolerance.
        tolerance_words = round(self.echo_tolerance * words_per_sec) + 5

        start_idx = max(0, estimated_word_index - tolerance_words)
        # The end of the window should be far enough out to contain all the words we heard.
        end_idx = min(len(tts_words), estimated_word_index + heard_word_count + tolerance_words)
        return tts_words, words_per_sec, time_offset, start_idx, end_idx

    def tts_words_near(self, tts_rate: float, utterance_start_time: float, heard_word_count: int) -> str:
        """The words Jarvis was probably saying when an utterance started ("" without TTS timing)."""
        window = self._tts_window(tts_rate, utterance_start_time, heard_word_count)
        if window is None:
            return ""
        tts_words, _rate, _offset, start_idx, end_idx = window
        return " ".join(tts_words[start_idx:end_idx])

    def _matches_tts_segment(self, heard_text: str, tts_rate: float, utterance_start_time: float) -> bool:
        """Checks if heard text matches the likely TTS segment playing at a given time.

        Uses two-phase approach:
        1. First check time-based segment (handles typical cases)
        2. If no match, search forward with extended window (handles TTS timing drift)

        TTS timing can drift significantly from calculated position due to:
        - Variable speech rate (pauses, emphasis)
        - System TTS buffering delays
        - Audio processing latency
        """
        window = self._tts_window(tts_rate, utterance_start_time, len(heard_text.split()))
        if window is None:
            return False
        tts_words, words_per_sec, time_offset, start_idx, end_idx = window

        # Phase 1: Check precise time-based segment
        relevant_tts_text = " ".join(tts_words[start_idx:end_idx])
        if relevant_tts_text:
            debug_log(f"checking TTS portion: time_offset={time_offset:.2f}s", "echo")
            if self._check_text_similarity(heard_text, relevant_tts_text):
                return True

        # Phase 2: Search forward for TTS timing drift
        # TTS often runs ahead of calculated position due to variable speech rate and buffering
        # Extend search forward by up to 8 seconds worth of text (conservative to avoid false positives)
        drift_seconds = 8.0
        drift_words = int(drift_seconds * words_per_sec)
        extended_start = end_idx  # Start where phase 1 ended
        extended_end = min(len(tts_words), end_idx + drift_words)

        if extended_end > extended_start:
            extended_segment = " ".join(tts_words[extended_start:extended_end])
            if extended_segment:
                debug_log(f"checking extended TTS portion (drift +{extended_end - extended_start} words)", "echo")
                # Use higher threshold (90) to reduce false positives in extended search
                if self._check_text_similarity(heard_text, extended_segment, threshold=90):
                    debug_log(f"matched in extended search (TTS timing drift)", "echo")
                    return True

        return False

    def cleanup_leading_echo_during_tts(self, heard_text: str, tts_rate: float, utterance_start_time: float) -> str:
        """Remove leading overlap against the TTS text to salvage user suffix during TTS.

        If the user starts speaking while TTS is active and their transcript begins with
        TTS content, trim that content and return the remainder so we can accept it.

        This uses a two-phase approach:
        1. First try a timing-based segment (fast, handles typical cases)
        2. If that fails, search the full TTS text (handles timing mismatches)
        """
        if not heard_text or not self._last_tts_text or not (self._tts_start_time > 0 and utterance_start_time > 0):
            return heard_text

        tts_words = self._last_tts_text.lower().strip().split()
        heard_words = heard_text.lower().strip().split()

        if not tts_words or not heard_words:
            return heard_text

        # Normalize tokens to ignore punctuation and curly quotes while comparing
        def _clean_token(token: str) -> str:
            t = token.replace("'", "'")
            # drop all non-alphanumeric except apostrophe
            return re.sub(r"[^a-z0-9']+", "", t)

        tts_clean = [_clean_token(w) for w in tts_words]
        heard_clean = [_clean_token(w) for w in heard_words]

        # Phase 1: Try timing-based segment first (faster for typical cases)
        # Use exact duration from Piper if available, otherwise estimate from WPM
        if self._tts_exact_duration and self._tts_exact_duration > 0:
            words_per_sec = len(tts_words) / self._tts_exact_duration
        else:
            words_per_sec = tts_rate / 60.0
        estimated_word_index = self._spoken_word_index(utterance_start_time, words_per_sec)
        tolerance_words = round(self.echo_tolerance * words_per_sec) + 5
        start_idx = max(0, estimated_word_index - tolerance_words)
        end_idx = min(len(tts_words), estimated_word_index + len(heard_words) + tolerance_words)
        segment_clean = tts_clean[start_idx:end_idx]

        max_overlap = 0
        if segment_clean:
            limit = min(len(segment_clean), len(heard_clean))
            for i in range(limit, 0, -1):
                if segment_clean[-i:] == heard_clean[:i]:
                    max_overlap = i
                    break

        # Phase 2: Search full TTS text for better match
        # Always try to find the longest overlap at TTS end, not just timing-based segment
        # This handles timing drift and finds cases where entire heard text is TTS
        limit = min(len(tts_clean), len(heard_clean))
        for i in range(limit, max(max_overlap, self._min_overlap_accept_words - 1), -1):
            if tts_clean[-i:] == heard_clean[:i]:
                if i > max_overlap:
                    debug_log(f"salvage: found longer match at TTS end ({i} vs {max_overlap} words)", "echo")
                    max_overlap = i
                break

        if 0 < max_overlap < len(heard_words) and max_overlap >= self._min_overlap_accept_words:
            cleaned_text = " ".join(heard_words[max_overlap:])
            debug_log(f"cleaned leading echo during TTS ({len(cleaned_text)} characters remain)", "echo")
            return cleaned_text

        # Phase 3: Fuzzy matching fallback for transcription differences
        # When exact word matching fails (e.g., "cuppa" vs "cup"), try fuzzy matching
        # on prefixes of heard text against the TTS TAIL (not full TTS)
        if len(heard_words) > self._min_overlap_accept_words:
            # Get the tail of TTS (last ~50% of words) - this is what would be echoed
            # when mic picks up the end of TTS playback
            tts_words_list = self._last_tts_text.lower().strip().split()
            tts_tail_start = max(0, len(tts_words_list) // 2)
            tts_tail = " ".join(tts_words_list[tts_tail_start:])
            tts_tail_normalized = self._normalize_for_comparison(tts_tail)

            # Try different split points in the heard text
            # Start from around 70% of words (likely some echo) and work down to min overlap
            min_prefix_words = self._min_overlap_accept_words
            max_prefix_words = min(len(heard_words) - 2, int(len(heard_words) * 0.85))

            for prefix_len in range(max_prefix_words, min_prefix_words - 1, -1):
                heard_prefix = " ".join(heard_words[:prefix_len])
                heard_prefix_normalized = self._normalize_for_comparison(heard_prefix)

                # Check if this prefix matches the TTS TAIL using partial_ratio
                # This ensures we're matching the END of TTS (the echo) not middle content
                score = fuzz.partial_ratio(heard_prefix_normalized, tts_tail_normalized)

                if score >= 85:
                    suffix = " ".join(heard_words[prefix_len:])
                    # Make sure suffix is meaningful (not just a word or two)
                    # AND that the suffix doesn't also match TTS (would mean pure echo)
                    if len(suffix.split()) >= 2:
                        suffix_normalized = self._normalize_for_comparison(suffix)
                        suffix_match = fuzz.partial_ratio(suffix_normalized, tts_tail_normalized)
                        # Only salvage if suffix is sufficiently DIFFERENT from TTS
                        if suffix_match < 70:
                            debug_log(
                                f"salvage (fuzzy): prefix_score={score}, suffix_score={suffix_match}", "echo"
                            )
                            return suffix

        return heard_text
    
    def salvage_after_echo_tail(self, heard_text: str) -> Optional[str]:
        """Find the rightmost echo-like window in heard and salvage the rest.

        The existing salvage paths (cleanup_leading_echo, the fuzzy Phase 3
        inside cleanup_leading_echo_during_tts) both have a blind spot for
        the common field pattern where:

          * Whisper mis-transcribes the first echo word (e.g. 'explores' →
            'laws'), breaking exact word-match salvage.
          * The real follow-up is short (1–3 words: "Who made it?"), so the
            fuzzy iteration — which prefers the shortest suffix — truncates
            it by one word ("made it" instead of "who made it").

        This helper scans right-to-left over word boundaries in `heard` and
        asks: does the window of N words ending here look like it came
        from the TTS tail? The rightmost position where that's true marks
        the end of the echo; everything after it is the user's real speech.

        Returns the salvaged tail, or None when the text is pure echo,
        pure non-echo, or too short to reason about.

        Kept separate from the existing salvage helpers rather than merged
        into them so their current behaviour (and callers) don't change —
        this runs as a last-resort salvage when the others return unchanged.
        """
        if not heard_text or not self._last_tts_text:
            return None

        tts_text = self._last_tts_text.lower().strip()
        heard_words_raw = heard_text.strip().split()
        heard_words = [w.lower() for w in heard_words_raw]
        if len(heard_words) < 4:
            # Too short to contain both echo and follow-up.
            return None

        # Look at the tail of TTS — the part most likely to have leaked into
        # the mic. ~20 words is enough to cover the typical phrase-length
        # echoes without picking up mid-response content.
        tts_words = tts_text.split()
        tail_words = tts_words[-20:] if len(tts_words) > 20 else tts_words
        tts_tail = " ".join(tail_words)
        tts_tail_normalized = self._normalize_for_comparison(tts_tail)

        # Window size for the "does this look like echo?" probe. Small enough
        # to find a boundary precisely; large enough that coincidental word
        # overlap (a single shared word like "the") doesn't score high.
        window_size = 5
        echo_threshold = 85  # partial_ratio score that counts as "echo-like"

        # Scan boundaries right-to-left so we find the RIGHTMOST echo window.
        # The salvage is heard_words[boundary:], so a higher boundary means
        # more echo stripped and more follow-up preserved.
        best_boundary: Optional[int] = None
        min_suffix_words = self.min_salvage_words
        # Boundary must leave at least min_suffix_words after it, and have
        # at least window_size words before it to form a meaningful window.
        max_boundary = len(heard_words) - min_suffix_words
        min_boundary = window_size

        for boundary in range(max_boundary, min_boundary - 1, -1):
            window = " ".join(heard_words[boundary - window_size:boundary])
            window_normalized = self._normalize_for_comparison(window)
            score = fuzz.partial_ratio(window_normalized, tts_tail_normalized)
            if score < echo_threshold:
                continue

            suffix_words = heard_words[boundary:]
            # Guard: suffix itself must NOT look like echo, otherwise we're
            # salvaging an echo continuation.
            suffix_normalized = self._normalize_for_comparison(" ".join(suffix_words))
            suffix_score = fuzz.partial_ratio(suffix_normalized, tts_tail_normalized)
            if suffix_score >= 70:
                continue

            best_boundary = boundary
            break

        if best_boundary is None:
            return None

        # Rebuild the salvage preserving original capitalisation/punctuation.
        salvaged = " ".join(heard_words_raw[best_boundary:]).strip()
        if not salvaged:
            return None
        debug_log(
            f"salvage_after_echo_tail: boundary={best_boundary}",
            "echo",
        )
        return salvaged

    def _salvage_suffix_from_echo(self, heard_text: str, tts_rate: float, utterance_start_time: float) -> Optional[str]:
        """Check if heard text has user speech after a TTS echo prefix.

        This handles the case where the microphone picks up the end of TTS
        followed by user speech. For example:
        - TTS: "...temperature will be around 10°C. A great day to grab a cuppa."
        - Heard: "10 degrees. A great day to grab a cup. Tell me a random topic."
        - Salvaged: "Tell me a random topic."

        Returns:
            Salvaged user speech if found, None otherwise
        """
        if not heard_text or not self._last_tts_text:
            return None

        # Use cleanup_leading_echo_during_tts which already handles this
        salvaged = self.cleanup_leading_echo_during_tts(heard_text, tts_rate, utterance_start_time)

        # If salvage returned something different, there's user speech
        if salvaged and salvaged != heard_text:
            return salvaged

        # Also try the simpler cleanup_leading_echo for cases where timing info isn't helpful
        salvaged = self.cleanup_leading_echo(heard_text)
        if salvaged and salvaged != heard_text:
            return salvaged

        return None

    def cleanup_leading_echo(self, heard_text: str) -> str:
        """Removes leading text from a query if it overlaps with the end of the last TTS."""
        if not heard_text or not self._last_tts_text:
            return heard_text

        # Normalize to handle TTS/Whisper differences (e.g., "5.7°C" vs "5.7 degrees Celsius")
        heard_normalized = self._normalize_for_comparison(heard_text)
        tts_normalized = self._normalize_for_comparison(self._last_tts_text)

        heard_words = heard_normalized.split()
        tts_words = tts_normalized.split()
        original_heard_words = heard_text.lower().strip().split()

        if not heard_words or not tts_words:
            return heard_text

        # Strip punctuation from words for comparison (handles "kensington," vs "kensington")
        def strip_punct(word: str) -> str:
            return re.sub(r"[^\w']", "", word)

        heard_clean = [strip_punct(w) for w in heard_words]
        tts_clean = [strip_punct(w) for w in tts_words]

        def _words_match(a: list, b: list) -> bool:
            """Check if two word lists match, allowing fuzzy per-word comparison."""
            if len(a) != len(b):
                return False
            for wa, wb in zip(a, b):
                if wa == wb:
                    continue
                # Allow fuzzy match for words Whisper may transcribe differently
                # (e.g. "tbilisi" vs "tvalisi")
                if fuzz.ratio(wa, wb) >= 70:
                    continue
                return False
            return True

        max_overlap = 0
        for i in range(min(len(tts_clean), len(heard_clean)), 0, -1):
            if _words_match(tts_clean[-i:], heard_clean[:i]):
                max_overlap = i
                break

        # Only cleanup if there's a remainder and the overlap is at least 2 words.
        if 0 < max_overlap < len(heard_words) and max_overlap >= 2:
            # Use original words for output (preserving capitalization etc.)
            # But we need to map normalized word count to original word count
            # This is approximate - normalized may have different word count
            original_word_count = len(original_heard_words)
            normalized_word_count = len(heard_words)
            if original_word_count == normalized_word_count:
                cleaned_text = " ".join(original_heard_words[max_overlap:])
            else:
                # Word count differs due to normalization - use normalized words
                cleaned_text = " ".join(heard_words[max_overlap:])
            debug_log(f"cleaned leading echo ({len(cleaned_text)} characters remain)", "echo")
            return cleaned_text

        return heard_text
    
    def strip_echo_prefix(self, heard_text: str) -> str:
        """Remove a leading run of words that Jarvis said anywhere in its last reply.

        For speech captured while the reply played, the echo can come from any
        part of it, not only its tail. The run must be at least
        ``min_salvage_words`` words long, matched word by word (allowing the
        same small transcription slips as ``cleanup_leading_echo``). Returns
        the rest, or ``heard_text`` unchanged when no such run leads it.
        """
        if not heard_text or not self._last_tts_text:
            return heard_text

        def _clean(word: str) -> str:
            return re.sub(r"[^\w']", "", word.lower())

        heard_words = heard_text.strip().split()
        heard_clean = [_clean(w) for w in heard_words]
        tts_clean = [w for w in (_clean(w) for w in self._normalize_for_comparison(self._last_tts_text).split()) if w]

        def _same(a: str, b: str) -> bool:
            return a == b or (bool(a) and bool(b) and fuzz.ratio(a, b) >= 70)

        longest = 0
        for start in range(len(tts_clean)):
            run = 0
            while (run < len(heard_clean) and start + run < len(tts_clean)
                   and _same(heard_clean[run], tts_clean[start + run])):
                run += 1
            longest = max(longest, run)

        if self.min_salvage_words <= longest < len(heard_words):
            remainder = " ".join(heard_words[longest:])
            debug_log(f"stripped {longest}-word echo prefix", "echo")
            return remainder
        return heard_text

    def should_reject_as_echo(self, heard_text: str, current_energy: float,
                            is_during_tts: bool = False, tts_rate: float = 200.0,
                            utterance_start_time: float = 0.0,
                            in_hot_window: bool = False) -> bool:
        """Main entry point for echo detection decision.

        Args:
            heard_text: Text heard from audio
            current_energy: Current audio energy level
            is_during_tts: Whether TTS is currently playing
            tts_rate: TTS speaking rate in words per minute
            utterance_start_time: When the utterance started
            in_hot_window: Whether we're in hot window mode (use higher threshold)
        """
        if not self._last_tts_text:
            return False

        # Use higher similarity threshold in hot window to reduce false rejections
        # of valid follow-up speech
        similarity_threshold = 92 if in_hot_window else 85

        debug_log(f"echo check: tts_available=True, is_during_tts={is_during_tts}, energy={current_energy:.4f}, hot_window={in_hot_window}", "echo")

        # --- Case 1: During TTS Playback ---
        # Use segment matching first to allow for interruptions like "stop".
        # But also fallback to full-TTS check for long utterances with timing drift.
        if is_during_tts:
            if self._matches_tts_segment(heard_text, tts_rate, utterance_start_time):
                debug_log(f"rejected as echo during TTS (segment match)", "echo")
                return True

            # Fallback: For long utterances (>4 words), check against full TTS at lower threshold.
            # This catches echoes with significant timing drift that segment matching misses.
            # Short utterances skip this to avoid false rejections of "stop", "quiet" etc.
            word_count = len(heard_text.split())
            if word_count > 4:
                # Use threshold 70 for during-TTS fallback (same as hot window after-TTS check)
                if self._check_text_similarity(heard_text, self._last_tts_text, threshold=70):
                    # Before rejecting, check if the match is concentrated in a prefix
                    # If there's user speech in the suffix, we should salvage it, not reject
                    salvaged = self._salvage_suffix_from_echo(heard_text, tts_rate, utterance_start_time)
                    if salvaged and salvaged != heard_text:
                        debug_log(f"full-TTS fallback: salvaged suffix from mixed echo+speech", "echo")
                        # Don't reject - there's user speech to salvage
                        # The caller should use cleanup_leading_echo_during_tts to get the clean text
                        return False
                    debug_log(f"rejected as echo during TTS (full-TTS fallback, {word_count} words)", "echo")
                    return True

            debug_log("NOT echo during TTS - text does not match segment or full TTS.", "echo")
            return False

        # --- Case 2: After TTS Playback ---
        # Decisions are based on when the utterance started.
        if self._last_tts_finish_time > 0 and utterance_start_time > 0:
            time_since_finish = utterance_start_time - self._last_tts_finish_time
            text_matches_full_tts = self._check_text_similarity(heard_text, self._last_tts_text, similarity_threshold)

            # Primary Cooldown Window (e.g., < 0.3s)
            if 0 <= time_since_finish < self.echo_tolerance:
                is_low_energy = current_energy < self._tts_energy_baseline * self.energy_spike_threshold
                if text_matches_full_tts and is_low_energy:
                    debug_log(f"rejected as echo in cooldown (text match + low energy)", "echo")
                    return True
                else:
                    debug_log(f"accepted in cooldown (high energy or no text match)", "voice")

            # Extended Delayed-Echo Window (e.g., < 1.5s)
            elif self.echo_tolerance <= time_since_finish < 1.5:
                if text_matches_full_tts:
                    debug_log(f"rejected as delayed echo in extended window (text match)", "echo")
                    return True

        # --- Default Case ---
        debug_log("NOT echo - outside of all detection windows.", "echo")
        return False
