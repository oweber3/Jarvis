"""Per-turn voice latency marks, reported through ``debug_log``.

A turn is anchored at the moment the user stopped speaking (the last voiced
VAD frame). Each stage logs its own duration and the elapsed time since that
anchor. An opt-in local JSON Lines trace contains only allowlisted stages,
relative timings and random turn IDs.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import math
import os
import threading
import time
from typing import Optional
from uuid import uuid4

from ..debug import debug_log

TRACE_ENV = "JARVIS_VOICE_LATENCY_FILE"
REPORT_STAGES = ("speech end", "transcript", "judge", "reply start", "first text", "first audio")
_STAGES = {stage: stage for stage in REPORT_STAGES}
_STAGES.update({
    "utterance finalised (VAD endpoint silence)": "endpoint",
    "intent judge": "judge",
    "collection started": "collection started",
    "fast-command match": "fast-command match",
    "dispatch": "dispatch",
    "reply engine": "reply complete",
    "TTS requested": "TTS requested",
    "first TTS audio": "first audio",
})
_TRACE_LOCK = threading.Lock()
_RECENT_TURNS: OrderedDict[tuple[str, float], str] = OrderedDict()
_MAX_RECENT_TURNS = 256


def _record(path: str, anchor: float, stage: str, elapsed: float, duration: Optional[float]) -> None:
    key = (path, anchor)
    with _TRACE_LOCK:
        turn_id = _RECENT_TURNS.get(key)
        records = []
        if turn_id is None:
            turn_id = uuid4().hex
            records.append({"stage": "speech end", "elapsed_ms": 0.0, "turn_id": turn_id})
        if stage != "speech end":
            mark = {"stage": stage, "elapsed_ms": elapsed, "turn_id": turn_id}
            if duration is not None and math.isfinite(duration):
                mark["duration_ms"] = duration
                if stage == "reply complete":
                    records.append({"stage": "reply start", "elapsed_ms": max(0.0, elapsed - duration),
                                    "turn_id": turn_id})
            records.append(mark)
        if records:
            with open(path, "a", encoding="utf-8") as trace:
                trace.write("".join(json.dumps(record, allow_nan=False) + "\n" for record in records))
        _RECENT_TURNS[key] = turn_id
        _RECENT_TURNS.move_to_end(key)
        if len(_RECENT_TURNS) > _MAX_RECENT_TURNS:
            _RECENT_TURNS.popitem(last=False)


class TurnLatency:
    """Elapsed-time marks for one voice turn, anchored at end of speech."""

    def __init__(self, speech_end: float) -> None:
        self.speech_end = speech_end

    def elapsed_ms(self, now: Optional[float] = None) -> float:
        return ((time.time() if now is None else now) - self.speech_end) * 1000.0

    def mark(self, stage: str, duration_ms: Optional[float] = None) -> None:
        elapsed = self.elapsed_ms()
        took = f" took {duration_ms:.0f} ms," if duration_ms is not None else ""
        debug_log(f"⏱️ {stage}:{took} +{elapsed:.0f} ms after speech end", "latency")
        path = os.environ.get(TRACE_ENV)
        if not path or not math.isfinite(elapsed):
            return
        if path.startswith(("\\\\", "//")):
            return
        label = "transcript" if stage.startswith("Whisper (queued ") else _STAGES.get(stage)
        if label:
            try:
                _record(path, self.speech_end, label, max(0.0, elapsed), duration_ms)
            except (OSError, ValueError):
                debug_log("⏱️ Voice latency trace could not be written", "latency")
