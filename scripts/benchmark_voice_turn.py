"""Measure the synthetic voice path or summarise a local Jarvis latency trace."""

import argparse
from array import array
from collections import defaultdict
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
from unittest.mock import patch


def timing_summary(samples):
    ordered = sorted(samples)
    p90 = ordered[math.ceil(0.9 * len(ordered)) - 1]
    return f"median {statistics.median(ordered):.3f} ms, p90 {p90:.3f} ms"


def configure_cli_output():
    # Windows pipes and redirected files can default to a legacy code page.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def run_synthetic(trace, turns, skip_judge):
    # The debug hook normally reads application settings. Scope its replacement
    # to this standalone process, including imports and the worker's lifetime.
    with patch("jarvis.debug.debug_log"), patch.dict(os.environ, {}, clear=False):
        from jarvis.listening import latency
        from jarvis.output import tts

        os.environ[latency.TRACE_ENV] = str(trace)

        class SyntheticVoice(tts._QueuedTTS):
            def _prepare(self):
                pass

            def _speak_once(self, reply):
                for sentence in reply._sentences_to_speak():
                    # Encode one fake PCM sample for each character. This sink
                    # discards the samples as soon as they are available.
                    if array("h", map(ord, sentence)):
                        reply._started()

        # 200 ms of synthetic, non-speech PCM at 16 kHz.
        pcm = array("h", [1200, -1200]) * 1600
        voice = SyntheticVoice(enabled=True)
        with patch.object(latency, "debug_log"), patch.object(tts, "debug_log"), patch.object(tts, "set_state"):
            voice.start()
            try:
                previous_anchor = None
                for _ in range(turns):
                    anchor = time.time()
                    while anchor == previous_anchor:
                        time.sleep(0)
                        anchor = time.time()
                    previous_anchor = anchor
                    turn = latency.TurnLatency(anchor)
                    turn.mark("speech end")
                    transcript = "jarvis benchmark" if any(pcm) else ""
                    turn.mark("transcript")
                    if not skip_judge:
                        _, _, request = transcript.partition(" ")
                        turn.mark("judge")
                    else:
                        request = transcript
                    turn.mark("reply start")
                    reply = f"Synthetic reply to {request}."
                    turn.mark("first text")
                    finished = threading.Event()
                    voice.speak(reply, completion_callback=finished.set,
                                first_audio_callback=lambda: turn.mark("first audio"))
                    if not finished.wait(5):
                        raise RuntimeError("synthetic voice did not finish")
            finally:
                voice.stop()


def report(trace):
    from jarvis.listening.latency import REPORT_STAGES

    turns = defaultdict(dict)
    with trace.open(encoding="utf-8") as source:
        for line in source:
            record = json.loads(line)
            stage, elapsed = record["stage"], record["elapsed_ms"]
            stages = turns[record["turn_id"]]
            if stage in REPORT_STAGES and math.isfinite(elapsed):
                stages[stage] = min(elapsed, stages.get(stage, elapsed))
    print(f"⏱️ Voice turn latency ({len(turns)} turns, relative to speech end)")
    for stage in REPORT_STAGES:
        samples = [stages[stage] for stages in turns.values() if stage in stages]
        summary = f"{timing_summary(samples)} ({len(samples)}/{len(turns)})" if samples else "absent"
        print(f"  🔹 {stage}: {summary}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--turns", type=int, default=30, help="number of synthetic turns")
    parser.add_argument("--skip-judge", action="store_true", help="bypass the synthetic judge")
    parser.add_argument("--trace", type=Path, help="summarise an existing JSON Lines trace")
    args = parser.parse_args(argv)
    if args.turns < 1:
        parser.error("⚠️ --turns must be positive")
    try:
        if args.trace is not None:
            report(args.trace)
        else:
            with tempfile.TemporaryDirectory(prefix="jarvis-voice-benchmark-") as directory:
                trace = Path(directory) / "timings.jsonl"
                run_synthetic(trace, args.turns, args.skip_judge)
                report(trace)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, ImportError) as error:
        parser.exit(1, f"⚠️ Could not complete the benchmark or read the timing trace ({type(error).__name__}).\n")
    return 0


if __name__ == "__main__":
    configure_cli_output()
    raise SystemExit(main())
