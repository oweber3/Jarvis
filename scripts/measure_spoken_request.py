"""Offline PC voice measurements with synthetic input and a scripted Codex app-server.

Run as python -m scripts.measure_spoken_request with src on PYTHONPATH.
Supply local Piper, faster-whisper and optional Silero files. No devices or network.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
import time
from unittest.mock import patch

import numpy as np

from tests.audio_harness.audio import fit, mix, music_bed, pink_noise, resample, silence

QUESTION = "Jarvis, can you explain why the sky is blue?"
ANSWER = "Air scatters blue light more than red light."


def phrase(voice, text):
    pcm, rate = voice.render(text)
    audio = resample(pcm.astype(np.float32) / 32768, rate)
    speech = np.flatnonzero(abs(audio) > .01)
    return audio[speech[0]:speech[-1] + 1]


def noise_trials(voice, question, folder, model, talk_only=False):
    from jarvis.listening.speech_detector import bundled_detector, load_silero
    from tests.audio_harness.listener_harness import ListenerHarness
    from jarvis.listening.listener import VoiceListener

    first = phrase(voice, "Jarvis, can you explain")
    last = phrase(voice, "why the sky is blue?")
    talk = phrase(voice, "The garden is full of flowers and the birds are singing.")
    seconds = 12
    beds = {"fan": pink_noise(seconds), "hum": np.sin(2 * np.pi * 120 * np.arange(seconds * 16000) / 16000),
            "music": music_bed(seconds), "talk": fit(talk, seconds)}
    for name, detector in [("WebRTC", None), ("Bundled", bundled_detector()), ("Silero", load_silero(folder)), ("Auto", bundled_detector())]:
        if name != "WebRTC" and detector is None:
            continue
        for gap in (0, .8):
            speech = np.concatenate([first, silence(gap), last]) if gap else question
            end = 2 + len(speech) / 16000
            for kind, bed in beds.items():
                if talk_only and (name != "Auto" or kind != "talk"):
                    continue
                for snr in (20, 10, 5):
                    if detector:
                        detector.reset()
                    with ListenerHarness({"speech_detector": "auto" if name == "Auto" else "webrtc",
                                          "fast_commands_enabled": False}) as h:
                        h.listener._silero = detector
                        dispatch = []
                        if name == "Auto":
                            h.listener.model = model
                            h.listener._whisper_device = "cpu"
                            h.transcriber = lambda a, *_: VoiceListener._transcribe_audio(h.listener, a)[0]
                            h.listener._dispatch_query = lambda text: dispatch.append((h.now, text))
                        h.play(mix(speech, bed, snr, offset=2))
                        if name == "Auto":
                            delays = [round(t - h.played[0].start - end, 2) for t, _ in dispatch]
                            print(f"  🎙️ Auto {kind} +{snr}dB pause={gap} dispatch={delays} "
                                  f"complete={any('blue' in text for _, text in dispatch)}")
                            continue
                        times = [c.end_time - h.played[0].start for c in h.whisper_calls]
                        # Count an endpoint only if the final word made it into this utterance.
                        ends = [t for t in times if t >= end]
                        delay = round(ends[0] - end, 2) if ends else "miss"
                        print(f"  🎧 {name} {kind} +{snr}dB pause={gap} endpoint={delay} "
                              f"cuts={sum(2 < t < end for t in times)}")


def trial(cfg, model, voice, question, rate, delay, folder, codex_delay):
    from jarvis.bridge import modes, runtime
    from jarvis.codex_bridge.service import BridgeService
    from jarvis.listening.intent_judge import IntentJudgment
    from jarvis.listening.listener import VoiceListener
    from jarvis.memory.conversation import DialogueMemory
    from tests.codex_bridge_fakes import FakeAppServer, make_cfg
    from tests.test_voice_latency import FakeOutputStream

    release = threading.Event()
    marks = {}
    vad_end = None
    trace = folder / f"{rate}-{delay}.jsonl"

    def judge(**kwargs):
        if delay is None:
            release.wait(30)
        else:
            time.sleep(delay)
        return IntentJudgment(True, "can you explain why the sky is blue?", False, "high", "script")

    def answer(turn):
        marks["codex"] = time.time()
        time.sleep(codex_delay)
        turn.answer("completed", ANSWER)
        turn.finish()

    class Output(FakeOutputStream):
        def start(self):
            callback = self.callback

            def capture(out, *args):
                callback(out, *args)
                if np.any(out):
                    marks.setdefault("sound", time.time())

            self.callback = capture
            super().start()

    bridge = BridgeService(make_cfg(codex_timeout_sec=30), FakeAppServer(answer), tools_provider=lambda cfg: {})
    bridge.prepare()
    listener = VoiceListener(None, replace(cfg, sample_rate=rate), voice, DialogueMemory())
    listener._intent_judge.judge = judge
    listener.model = model
    listener._whisper_device = "cpu"
    listener._stream_samplerate = rate
    listener._configure_audio(20)
    block = rate // 50
    mic = resample(np.concatenate([silence(.4), question, silence(12)]), 16000, rate)
    mic = np.repeat(mic[:, None], 2, axis=1)
    with patch("sounddevice.OutputStream", Output), patch.object(modes, "active_mode", lambda: "codex"), \
            patch.object(runtime, "get_service", lambda: bridge), \
            patch.dict(os.environ, JARVIS_VOICE_LATENCY_FILE=str(trace)):
        worker = listener._start_speech_detector()
        if worker:
            worker.join(3)
        listener._start_transcription_worker()
        try:
            start = time.time()
            end = start + .4 + len(question) / 16000
            for i in range(0, len(mic) - block, block):
                time.sleep(max(0, start + (i + block) / rate - time.time()))
                listener._on_audio(mic[i:i + block], block, None, None)
                try:
                    result = listener._transcription_results_q.get_nowait()
                except queue.Empty:
                    pass
                else:
                    vad_end = result.speech_end_time
                    listener._handle_transcription_result(result)
                listener._consume_audio_block(listener._audio_q.get_nowait())
                if ("sound" in marks and not listener._pending_replies and not listener._waits
                        and not voice.is_speaking() and not voice._queue):
                    break
                if time.time() > end + 3 and not marks and not listener._speech_pending() and not listener._pending_replies:
                    break
        finally:
            listener.stop()
            release.set()
            listener._finish_transcription_worker()
            bridge.close()
    timings = {k: round((v - end) * 1000) for k, v in marks.items()}
    if trace.exists() and vad_end is not None:
        for record in map(json.loads, trace.read_text().splitlines()):
            timings[record["stage"]] = round(record["elapsed_ms"] + (vad_end - end) * 1000)
    label = "never" if delay is None else f"{delay} s"
    print(f"  ⏱️ {rate} Hz judge={label}, ms from last word {timings}")
    return "sound" in marks and "codex" in marks and "first audio" in timings


def main(folder):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("voice", type=Path)
    parser.add_argument("model", type=Path)
    parser.add_argument("--talk-only", action="store_true")
    parser.add_argument("--noise", type=Path, help="folder containing verified Silero")
    parser.add_argument("--rates", type=int, nargs="+", default=[16000, 44100, 48000])
    parser.add_argument("--threads", type=int, default=None)
    parser.add_argument("--codex-delay", type=float, default=1.5)
    parser.add_argument("--judge", nargs="+", default=["1", "never"])
    args = parser.parse_args()
    if not args.voice.is_file() or not (args.model / "tokenizer.json").is_file():
        parser.error("Supply local voice and Whisper files")
    from faster_whisper import WhisperModel
    from jarvis.config import load_settings
    from jarvis.output.tts import PiperTTS

    from jarvis.listening.listener import whisper_threads
    args.threads = args.threads or whisper_threads()
    cfg = replace(load_settings(), windows_tools_enabled=False, codex_share_foreground_window=False,
                  codex_share_desktop_referents=False, fast_commands_enabled=False)
    voice = PiperTTS(model_path=str(args.voice), noise_scale=0, noise_w=0)
    voice.start()
    try:
        question = phrase(voice, QUESTION)
        start = time.perf_counter()
        model = WhisperModel(str(args.model), device="cpu", compute_type="int8", cpu_threads=args.threads,
                             local_files_only=True)
        print(f"🔥 CPU model load {time.perf_counter() - start:.3f} s, {args.threads} threads")
        list(model.transcribe(question, without_timestamps=True)[0])
        if args.noise:
            noise_trials(voice, question, args.noise, model, args.talk_only)
        results = [trial(cfg, model, voice, question, rate, None if delay == "never" else float(delay),
                         folder, args.codex_delay)
                   for delay in args.judge for rate in args.rates]
        return int(not all(results))
    finally:
        voice.stop()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home, patch.dict(
            os.environ, HOME=home, USERPROFILE=home, JARVIS_CONFIG_PATH=str(Path(home) / "config.json"),
            HF_HUB_OFFLINE="1"):
        raise SystemExit(main(Path(home)))
