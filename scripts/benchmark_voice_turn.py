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


def compare_early(turns, delay_ms):
    """Time the actual listener, engine gates and dispatch with synthetic inference."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import redirect_stdout
    import io
    from types import SimpleNamespace

    with patch("jarvis.debug.debug_log"), patch.dict(os.environ, {"JARVIS_VOICE_LATENCY_FILE": ""}):
        from jarvis.bridge import modes, runtime
        from jarvis.bridge.tools import BridgeOutcome
        from jarvis.config import get_default_config
        from jarvis.listening.intent_judge import IntentJudgment
        from jarvis.listening.listener import VoiceListener, _TranscriptionResult
        from jarvis.reply import engine

        cfg = SimpleNamespace(**get_default_config())
        cfg.voice_debug = False
        cfg.fast_commands_enabled = cfg.windows_tools_enabled = cfg.location_enabled = False
        cfg.mcps = {}
        cfg.tool_model = ""
        query = "explain the seasons"
        delay = delay_ms / 1000
        stamps = {}

        def judge(**kwargs):
            time.sleep(delay)
            stamps["judge"] = time.perf_counter()
            return IntentJudgment(True, query, False, "high", "")

        def inference(*args, **kwargs):
            stamps["start"] = time.perf_counter()
            time.sleep(delay)
            return BridgeOutcome("reply", "Synthetic answer.")

        def local(**kwargs):
            inference()
            return []

        service = SimpleNamespace(mode="codex", is_busy=lambda: False, run_request=inference)
        print(f"⏱️ Synthetic judge and reply delays of {delay_ms:g} ms each, {turns} pairs per route")
        # Worst ordering on a serial server. Model a reply taking the only
        # slot just before judgement, separately from the real listener paths.
        penalties = []
        with ThreadPoolExecutor(max_workers=1) as server:
            for _ in range(turns):
                start = time.perf_counter()
                server.submit(judge).result()
                alone = stamps["judge"] - start
                start = time.perf_counter()
                server.submit(inference)
                server.submit(judge).result()
                penalties.append((stamps["judge"] - start - alone) * 1000)
        print(f"  📏 Simulated serial server, reply queued first | extra judge delay {statistics.median(penalties):.1f} ms")
        for label, mode, send in (("local", "local", False), ("cloud off", "codex", False),
                                  ("cloud on", "codex", True)):
            results = []
            with (redirect_stdout(io.StringIO()), patch.object(modes, "active_mode", return_value=mode),
                  patch.object(runtime, "get_service", return_value=service if mode != "local" else None),
                  patch.object(engine, "select_tools", local),
                  patch.object(engine, "plan_query", return_value=["Reply to the user."]),
                  patch.object(engine, "chat_with_messages",
                               return_value={"message": {"content": "Synthetic answer."}})):
                listener = VoiceListener(None, cfg, None, None)
                listener._intent_judge = SimpleNamespace(available=True, judge=judge)
                done = threading.Event()

                def deliver(reply, *args, **kwargs):
                    stamps["delivery"] = time.perf_counter()
                    listener._end_engagement()
                    done.set()

                listener._speak_reply = deliver
                try:
                    for pair in range(turns + 1):  # exclude a warm-up pair
                        row = {}
                        for early in ((True, False) if pair % 2 else (False, True)):
                            cfg.early_cloud_requests = early and send
                            done.clear()
                            stamps.clear()
                            now = time.time()
                            # Both routes receive the transcript after the same collection pause.
                            end = now - cfg.voice_collect_seconds
                            start = time.perf_counter()
                            listener._handle_transcription_result(_TranscriptionResult(
                                "Jarvis, " + query, "en", (), end - 1, end, end, .1, 0, False, 0))
                            while not done.is_set() or listener._pending_replies:
                                listener._check_query_timeout()
                                if time.perf_counter() - start > 2 * delay + 5:
                                    raise RuntimeError("synthetic voice turn timed out")
                                time.sleep(.001)
                            row[early] = {k: (v - start) * 1000 for k, v in stamps.items()}
                        if pair:
                            results.append(row)
                finally:
                    listener.stop()

            def median(early, key):
                return statistics.median(row[early][key] for row in results)

            def gain(key):
                return statistics.median(row[False][key] - row[True][key] for row in results)

            overlaps = sum(row[True]["start"] < row[True]["judge"] for row in results)
            print(f"  🔹 {label} | early calls {overlaps}/{turns} | first model call {median(False, 'start'):.1f} to {median(True, 'start'):.1f} ms"
                  f" | start gain {gain('start'):.1f} ms | delivery gain {gain('delivery'):.1f} ms"
                  f" | judge {median(False, 'judge'):.1f} to {median(True, 'judge'):.1f} ms")


def compare_streaming(turns, delay_ms, sentences=4):
    """Time first audio and the end of a local reply, spoken whole or sentence by sentence.

    The listener, engine, sentence cutter and voice queue are real. The model sends one sentence per delay
    and each takes half a delay to say, both simulated.
    """
    from contextlib import redirect_stdout
    import io
    from types import SimpleNamespace

    with patch("jarvis.debug.debug_log"), patch.dict(os.environ, {"JARVIS_VOICE_LATENCY_FILE": ""}):
        from jarvis.bridge import modes
        from jarvis.config import get_default_config
        from jarvis.listening.listener import VoiceListener
        from jarvis.llm import OllamaBackend
        from jarvis.llm.backend import ChatEnd, TextDelta
        from jarvis.output import tts
        from jarvis.reply import engine

        cfg = SimpleNamespace(**get_default_config())
        cfg.voice_debug = cfg.fast_commands_enabled = cfg.windows_tools_enabled = cfg.location_enabled = False
        cfg.hot_window_enabled = False
        cfg.mcps, cfg.tool_model = {}, ""
        delay = delay_ms / 1000
        written = [f"This is sentence number {index} of the answer. " for index in range(sentences)]
        stamps = {}

        class SyntheticModel(OllamaBackend):
            def stream_chat(self, *args, **kwargs):
                for sentence in written:
                    time.sleep(delay)
                    for word in sentence.split(" ")[:-1]:
                        yield TextDelta(word + " ")
                yield ChatEnd({"message": {"role": "assistant", "content": "".join(written)}})

        class SyntheticVoice(tts._QueuedTTS):
            def _prepare(self):
                pass

            def _speak_once(self, reply):
                for text in reply._sentences_to_speak():
                    stamps.setdefault("first audio", time.perf_counter())
                    time.sleep(delay / 2 * text.count("."))
                stamps["last audio"] = time.perf_counter()

        voice = SyntheticVoice(enabled=True)
        results = {False: [], True: []}
        with (redirect_stdout(io.StringIO()), patch.object(modes, "active_mode", return_value="local"),
              patch.object(engine, "get_llm_backend", return_value=SyntheticModel("http://127.0.0.1:1")),
              patch.object(engine, "select_tools", return_value=["stop"]), patch.object(tts, "set_state")):
            voice.start()
            listener = VoiceListener(None, cfg, voice, None)
            try:
                for pair in range(turns + 1):  # exclude a warm-up pair
                    for streamed in ((True, False) if pair % 2 else (False, True)):
                        SyntheticVoice.speaks_sentences = streamed
                        stamps.clear()
                        start = time.perf_counter()
                        listener._dispatch_query("explain the seasons")
                        while "last audio" not in stamps or listener._pending_replies:
                            if time.perf_counter() - start > 2 * sentences * delay + 5:
                                raise RuntimeError("synthetic voice turn timed out")
                            time.sleep(.001)
                        if pair:
                            results[streamed].append({k: (v - start) * 1000 for k, v in stamps.items()})
            finally:
                listener.stop()
                voice.stop()
    print(f"⏱️ Simulated model, {sentences} sentences {delay_ms:g} ms apart, {delay_ms / 2:g} ms to say each,"
          f" {turns} pairs")
    for stage in ("first audio", "last audio"):
        whole, streamed = (timing_summary([row[stage] for row in results[mode]]) for mode in (False, True))
        print(f"  🔹 {stage} | whole reply: {whole} | by sentence: {streamed}")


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
    parser.add_argument("--judge-delay-ms", type=float, help="compare early preparation with simulated inference")
    parser.add_argument("--sentence-delay-ms", type=float,
                        help="compare whole and sentence-by-sentence speech with a simulated model")
    parser.add_argument("--skip-judge", action="store_true", help="bypass the synthetic judge")
    parser.add_argument("--trace", type=Path, help="summarise an existing JSON Lines trace")
    args = parser.parse_args(argv)
    if args.turns < 1:
        parser.error("⚠️ --turns must be positive")
    delays = [delay for delay in (args.judge_delay_ms, args.sentence_delay_ms) if delay is not None]
    if delays and (len(delays) > 1 or not math.isfinite(delays[0]) or delays[0] < 0 or args.trace or args.skip_judge):
        parser.error("⚠️ Use a non-negative delay alone with --turns")
    try:
        if args.judge_delay_ms is not None:
            compare_early(args.turns, args.judge_delay_ms)
        elif args.sentence_delay_ms is not None:
            compare_streaming(args.turns, args.sentence_delay_ms)
        elif args.trace is not None:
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
