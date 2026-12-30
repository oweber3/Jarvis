"""Opportunistic local speech recognition for the active Autopilot session only."""
from __future__ import annotations

import math
import os
import threading
from concurrent.futures import Future

from ..autopilot.protocol import LEVEL_CONTROL, LEVEL_GUIDE
from ..debug import debug_log
from ..utils.redact import redact
from .wake_detection import extract_query_after_wake

PASS_SEC = .16
FIRST_SEC = .54
MAX_SEC = 12
UNCHANGED_SEC = 1.0


def _key(word):
    return word.casefold().strip(".,!?;:。？！、")


class Agreement:
    """Only whole words that both readings share, retaining the current punctuation."""

    def __init__(self):
        self.previous = []
        self.changed = 0.

    def update(self, text, seconds):
        tokens = text.split()
        current = [_key(word) for word in tokens]
        size = 0
        for left, right in zip(self.previous, current):
            if left != right:
                break
            size += 1
        if self.previous != current:
            self.changed = seconds
        self.previous = current
        return " ".join(tokens[:size]), bool(size and seconds - self.changed >= UNCHANGED_SEC)


class Decoder:
    """One independent CPU decoder. Neither the final model nor its queue or lock is shared."""

    def __init__(self):
        self.model = None
        self.busy = threading.Lock()
        self.unavailable = False

    def start(self, listener, frames):
        if self.unavailable or not self.busy.acquire(blocking=False):
            return None
        future = Future()

        def decode():
            try:
                import numpy as np
                from .listener import _faster_whisper_model_class, _faster_whisper_source, _resample
                cfg = listener.cfg
                if self.model is None:
                    source = _faster_whisper_source(cfg.whisper_model, local_only=True)
                    self.model = _faster_whisper_model_class()(
                        source, device="cpu", compute_type="int8", local_files_only=True,
                        cpu_threads=min(2, max(1, (os.cpu_count() or 4) // 2)))
                if not frames:  # page in the decoder while the first words are arriving
                    future.set_result(("", None))
                    return
                audio = _resample(np.concatenate(frames).reshape(-1),
                                  getattr(listener, "_stream_samplerate", listener._samplerate), 16000)
                language = getattr(cfg, "whisper_language", "") or None
                # Bound encoder padding as well as the samples. Whisper normally pads even a word to 30 s.
                segments, info = self.model.transcribe(
                    np.pad(audio, (0, 1280)), language=language, beam_size=1, temperature=0., without_timestamps=True,
                    condition_on_previous_text=False, max_new_tokens=min(96, 16 + len(audio) // 1600),
                    chunk_length=max(6, math.ceil(len(audio) / 16000) + 1))
                accepted, _ = listener._filter_noisy_segments(list(segments), private=True)
                text = " ".join(s.text for s in accepted).strip()
                future.set_result(("" if listener._is_repetitive_hallucination(text) else text, info.language))
            except Exception as exc:
                self.unavailable = self.model is None
                debug_log(f"live Whisper pass unavailable ({type(exc).__name__})", "voice")
                future.set_result(("", None))
            finally:
                self.busy.release()

        if listener._start_voice_worker(decode, "autopilot-whisper") is None:
            self.busy.release()
            return None
        return future


def hand_back(service, query, language):
    """End the session or return it to Guide when that is all that was said. Anyone may lower what Jarvis can do, so
    this needs no name, recognised voice, fast-command setting or correct guess at the language of a few words."""
    from ..fastpath.matcher import match
    for locale in dict.fromkeys((language or "en", "en")):
        command = match(redact(query), locale, available_tools=("autopilotControl",))
        if command is not None:
            break
    else:
        return False
    if command.args.get("action") == "stop":
        service.stop("stop phrase")
    elif service.level == LEVEL_CONTROL and command.args.get("level") != LEVEL_CONTROL:
        service._deliver_text(service.hand_back())
    else:
        return False
    return True


class Rolling:
    def __init__(self, listener, voice):
        self.listener, self.voice = listener, voice
        self.agreement = Agreement()
        self.future = None
        self.sampled = 0.
        self.next = FIRST_SEC
        self.waiting = False

    def at_limit(self, timestamp):
        return timestamp - self.listener._utterance_onset_time >= MAX_SEC

    def tick(self, timestamp):
        """Called on the listener thread. Return true to take a full reading even with stuck VAD."""
        listener, voice = self.listener, self.voice
        if voice.is_set():
            return False
        seconds = timestamp - listener._utterance_onset_time
        if seconds >= 2 and not self.waiting and not self.agreement.previous:
            self.waiting = True
            detail = ("Live transcription unavailable, waiting for the full sentence"
                      if listener._live_decoder.unavailable else "Waiting for Whisper to recognise speech")
            if voice.session.phase == "listening":
                voice.service._phase(voice.session, "listening", detail)
        if self.future is not None:
            if not self.future.done():
                return False
            text, language = self.future.result()
            self.future = None
            stable, ended = self.agreement.update(text, self.sampled)
            if voice.session.loop:
                cfg = listener.cfg
                voice.heard(extract_query_after_wake(text.lower(), cfg.wake_word, list(cfg.wake_aliases)), language)
            if stable:
                self._heard(stable, language)
            if ended:
                debug_log("live words settled, requesting full transcription", "voice")
                return True
        if (self.next <= seconds <= MAX_SEC and not listener._silence_frames
                and not listener._transcription_jobs_q.unfinished_tasks and not listener._capture_backlog_pending()):
            self.sampled, self.next = seconds, seconds + PASS_SEC
            self.future = listener._live_decoder.start(listener, tuple(listener._utterance_frames))
        return False

    def _heard(self, stable, language):
        from ..tools.confirmation import get_confirmation_store
        listener, voice = self.listener, self.voice
        echo = listener.echo_detector
        if listener._playback is not None or (echo._tts_start_time and (echo._last_tts_finish_time < echo._tts_start_time or
                                       listener._utterance_onset_time < echo._last_tts_finish_time + echo.echo_tolerance)):
            return  # only the final transcript can pass the acoustic checks
        cfg = listener.cfg
        query = extract_query_after_wake(stable.lower(), cfg.wake_word, list(cfg.wake_aliases))
        if listener._is_bare_stop(query):
            voice.service.stop("stop phrase")
            return
        steady = self.sampled - self.agreement.changed >= .4  # not the beginning of a longer sentence
        if steady and hand_back(voice.service, query, language):
            return
        if listener._speaker_verifier is not None or get_confirmation_store().has_pending():
            return
        session = voice.session
        if not session.slow:
            voice.service._phase(session, session.phase, redact(stable)[-100:])
        if query and (len(query.split()) >= 2 or len(query) >= 6 or steady):
            voice.submit(query, language)


def prepare(listener):
    """Warm local recognition when the frame appears, even in continuous background sound."""
    from ..autopilot import session
    owner = session.capture_owner()
    if owner is None or not owner.session or owner is not listener._capture_owner:
        return
    if listener._live_decoder is None:
        listener._live_decoder = Decoder()
        listener._live_decoder.start(listener, ())


def begin(listener):
    from ..autopilot import session
    service = session.get_service()
    if service is None or not service.active or listener._live_decoder is None:
        return None
    generation = listener._dictation_generation
    owner = listener._capture_owner
    voice = service.speech(lambda: session.capture_owner() is owner and listener._transcription_is_current(generation))
    if voice is None:
        return None
    return Rolling(listener, voice)


def finish(listener, voice, text, start, end):
    """Only a full reading reaches the existing, time-bound approval path."""
    from ..tools.confirmation import get_confirmation_store, match_voice_response, VoiceResponseStatus
    from ..fastpath.dispatcher import match_command
    if voice.is_set():
        return
    cfg = listener.cfg
    language = listener._last_detected_language or "en"
    addressed = voice.addressed = listener._wake_timestamp is not None
    query = extract_query_after_wake(text, cfg.wake_word, list(cfg.wake_aliases))
    if not query or hand_back(voice.service, query, language):
        return
    if voice.cut:
        if not get_confirmation_store().has_pending():
            voice.submit(query, language)
        return
    if not listener._session_only and listener._handle_pending_confirmation(text, start, end):
        return
    store = get_confirmation_store()
    if store.has_pending() and match_voice_response(query, language) != VoiceResponseStatus.UNRELATED:
        return
    command = match_command(query, cfg, language, addressed=addressed)
    if command is not None and (command.tool_name == "autopilotControl" or
                                not listener._session_only and not voice.steps and voice.idle.is_set()):
        if not listener._session_only:
            listener._request_addressed = addressed
            listener._request_may_control = True
            listener._request_session_only = False
            listener._request_own_words = True
            listener._dispatch_query(query)
        return
    if not listener._session_only:
        turn = listener._turn
        voice.aside = lambda question: listener._reply_to_aside(question, language, turn, addressed, voice.progress)
    voice.submit(query, language, final=True)
