"""Measure WAV recordings or mono 16 kHz float32 NPZ clips. Each array is one complete request."""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

from jarvis.listening.speech_detector import WebRTC, load_silero
from jarvis.listening.turn_end import load_smart_turn


def _outside_git(path):
    resolved = path.resolve()
    if any((parent / ".git").exists() for parent in (resolved, *resolved.parents)):
        raise ValueError("Recordings must be outside Git checkouts")


def _wav(path):
    import av

    resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
    with path.open("rb") as stream, av.open(stream, format="wav") as container:
        frames = [out for frame in container.decode(audio=0) for out in resampler.resample(frame)]
        frames.extend(resampler.resample(None))
        return np.concatenate([frame.to_ndarray().ravel() for frame in frames])


def recordings(folder):
    _outside_git(folder)
    for path in sorted(folder.iterdir()):
        suffix = path.suffix.lower()
        if suffix not in (".wav", ".npz"):
            continue
        _outside_git(path)
        if suffix == ".wav":
            yield path.name, _wav(path)
        else:
            with np.load(path, allow_pickle=False) as archive:
                for key in archive.files:
                    yield None, archive[key].astype(np.float32)


def _validated(folder):
    for name, audio in recordings(folder):
        if audio.ndim != 1 or audio.size < 1600 or not np.isfinite(audio).all():
            raise ValueError("Expected finite mono clips of at least 100 ms")
        yield name, audio


def load_speech(folder, pauses=None):
    labels = json.loads(pauses.read_text(encoding="utf-8-sig")) if pauses else {}
    if not isinstance(labels, dict):
        raise ValueError("Expected a JSON object mapping WAV names to pause starts in seconds")
    speech, probes = [], []
    for name, audio in _validated(folder):
        speech.append(audio)
        if pauses is None:
            probes.append(paused_prefix(audio))
            continue
        starts = labels.pop(name, [])
        if not isinstance(starts, list):
            raise ValueError("Expected a list of pause starts for each WAV file")
        for start in starts:
            if type(start) not in (float, int) or not 0 < start < audio.size / 16000:
                raise ValueError("Invalid pause start")
            end = round(start * 16000) + 3200
            if end >= audio.size:
                raise ValueError("A pause must leave room for a 200 ms probe and continuation")
            probes.append(audio[:end])
    if labels or (pauses and not probes):
        raise ValueError("Pause labels must reference existing WAV recordings")
    return speech, probes


def synthetic_negatives():
    rng = np.random.default_rng(0)
    groups = {"silence": [], "white noise": [], "hum": [], "typing": [], "tones": []}
    t = np.arange(16000) / 16000
    for i in range(10):
        groups["silence"].append(np.zeros_like(t))
        for level in (0.001, 0.01):
            groups["white noise"].append(rng.normal(0, level, len(t)))
        phase = 2 * np.pi * (50 if i % 2 else 60) * t + rng.uniform(0, 2 * np.pi)
        groups["hum"].append(0.05 * np.sin(phase) + 0.02 * np.sin(phase * 3))
        clicks = np.zeros_like(t)
        for offset in rng.integers(0, len(t) - 480, size=7):
            clicks[offset:offset + 480] += rng.normal(0, 0.08, 480) * np.exp(-180 * t[:480])
        groups["typing"].append(clicks)
        frequencies = np.repeat(rng.uniform(200, 1800, 5), 3200)
        groups["tones"].append(0.08 * np.sin(2 * np.pi * frequencies * t))
    return groups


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
    results_by_group = [("missed speech", positive, False)]
    for label, clips in negatives.items():
        results_by_group.append((f"{label} false speech", [heard(x) for x in clips], True))
    print(f"🎙️ {name} per 20 ms frame, {speed(times)}")
    for label, results, error in results_by_group:
        missing = results.count(None)
        print(f"  📊 {label} {results.count(error)}/{len(results) - missing}, unavailable {missing}")


def measure_turn(detector, speech, probes):
    if detector is None:
        print("⚠️ Smart Turn unavailable")
        return
    complete = (np.pad(x, (0, 3200)) for x in speech)
    for label, clips in (("early cut-offs", probes), ("finished", complete)):
        results, times = [], []
        for clip in clips:
            start = time.perf_counter()
            decision = detector.submit(clip)
            result = decision.probability() if decision else None
            if result is not None:
                times.append(1000 * (time.perf_counter() - start))
            results.append(result)
        print(f"⏱️ Smart Turn {label}, unavailable {results.count(None)}, {speed(times)}")
        for threshold in (0.5, 0.7, 0.9, 0.95):
            count = sum(value is not None and value > threshold for value in results)
            print(f"  📊 Above {threshold}, {count}/{len(times)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--models", required=True, type=Path)
    parser.add_argument("--noise", type=Path, help="WAV or NPZ clips without speech")
    parser.add_argument("--pauses", type=Path, help="JSON mapping WAV filenames to pause starts in seconds")
    parser.add_argument("--download", action="store_true", help="Fetch missing or damaged models")
    args = parser.parse_args()
    try:
        speech, probes = load_speech(args.folder, args.pauses)
        negatives = {f"synthetic {k}": v for k, v in synthetic_negatives().items()}
        if args.noise:
            negatives["recorded"] = [audio for _, audio in _validated(args.noise)]
    except (OSError, ValueError) as exc:
        parser.error(f"⚠️ {exc}" if type(exc) is ValueError else "⚠️ Could not read recordings or labels")
    if not speech:
        parser.error("⚠️ No speech clips found")
    print("⚠️ Synthetic speech and inserted pauses are weak evidence for turn-taking.")
    print("🔈 Using labelled pauses" if args.pauses else "🔈 Using inserted pauses")
    measure_vad("WebRTC", WebRTC(), speech, negatives)
    measure_vad("Silero", load_silero(args.models, download=args.download), speech, negatives)
    measure_turn(load_smart_turn(args.models, download=args.download), speech, probes)


if __name__ == "__main__":
    main()
