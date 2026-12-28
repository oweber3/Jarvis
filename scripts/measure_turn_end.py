"""Measure 16 kHz mono float32 NPZ clips. Each array is one complete request."""
from __future__ import annotations

import argparse
import time
from pathlib import Path

import numpy as np

from jarvis.listening.speech_detector import WebRTC, load_silero
from jarvis.listening.turn_end import load_smart_turn


def recordings(folder):
    for path in sorted(folder.glob("*.npz")):
        with np.load(path, allow_pickle=False) as archive:
            for key in archive.files:
                audio = archive[key]
                if audio.ndim != 1 or audio.size < 1600 or not np.isfinite(audio).all():
                    raise ValueError("Expected finite mono clips of at least 100 ms")
                yield audio.astype(np.float32)


def paused_prefix(audio):
    """Stop at a quiet 20 ms interval in the middle third, then simulate 200 ms silence."""
    middle = audio[len(audio) // 3:2 * len(audio) // 3]
    frames = np.lib.stride_tricks.sliding_window_view(middle, 320)[::80]
    cut = len(audio) // 3 + 80 * np.argmin(np.mean(frames ** 2, axis=1)) + 160
    return np.pad(audio[:cut], (0, 3200))


def speed(times):
    if not times:
        return "no timings"
    median, tail = np.percentile(times, [50, 95])
    return f"{len(times)} trials, median {median:.3f} ms, p95 {tail:.3f} ms"


def measure_vad(name, detector, speech, negatives):
    times = []
    if detector is None:
        print(f"⚠️ {name} unavailable")
        return

    def heard(audio):
        detector.reset()
        pcm = np.clip(audio * 32768, -32768, 32767).astype(np.int16)
        voiced = False
        for frame in pcm[:len(pcm) // 320 * 320].reshape(-1, 320):
            start = time.perf_counter()
            result = detector.feed(frame)
            times.append(1000 * (time.perf_counter() - start))
            if result is None:
                return None
            voiced |= result
        return voiced

    positive = [heard(x) for x in speech]
    negative = [heard(x) for x in negatives]
    print(f"🎙️ {name} per 20 ms frame, {speed(times)}")
    for label, results, error in (("missed speech", positive, False), ("false speech", negative, True)):
        missing = results.count(None)
        print(f"  📊 {label} {results.count(error)}/{len(results) - missing}, unavailable {missing}")


def measure_turn(detector, speech):
    if detector is None:
        print("⚠️ Smart Turn unavailable")
        return
    for label, transform in (("early cut-offs", paused_prefix), ("finished", lambda x: np.pad(x, (0, 3200)))):
        results, times = [], []
        for audio in speech:
            clip = transform(audio)
            start = time.perf_counter()
            decision = detector.submit(clip)
            result = decision.result() if decision else None
            if result is not None:
                times.append(1000 * (time.perf_counter() - start))
            results.append(result)
        print(f"⏱️ Smart Turn {label} {results.count(True)}/{len(times)}, "
              f"unavailable {results.count(None)}, {speed(times)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--models", required=True, type=Path)
    parser.add_argument("--noise", type=Path, help="NPZ clips without speech")
    parser.add_argument("--download", action="store_true", help="Fetch missing or damaged models")
    args = parser.parse_args()
    speech = list(recordings(args.folder))
    if not speech:
        parser.error("⚠️ No speech clips found")
    print("⚠️ Synthetic speech and inserted pauses are weak evidence for turn-taking.")
    if args.noise:
        negatives = list(recordings(args.noise))
    else:
        rng = np.random.default_rng(0)
        negatives = [rng.normal(0, level, 16000).astype(np.float32)
                     for level in (0, 0.001, 0.01) for _ in range(10)]
        print("🔈 Negative clips include silence and white noise at two levels, ten each.")
    measure_vad("WebRTC", WebRTC(), speech, negatives)
    measure_vad("Silero", load_silero(args.models, download=args.download), speech, negatives)
    measure_turn(load_smart_turn(args.models, download=args.download), speech)


if __name__ == "__main__":
    main()
