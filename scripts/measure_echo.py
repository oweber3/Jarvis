"""Measure offline AEC3 on microphone and speaker WAV files."""

import argparse
import re
import sys
from math import gcd
from pathlib import Path
from time import perf_counter_ns

import numpy as np
from scipy import signal
from scipy.io import wavfile

RATE = 16000
FRAME = RATE // 100
REPO = Path(__file__).resolve().parents[1]


def read_wav(path):
    rate, samples = wavfile.read(path)
    if samples.dtype.kind in "iu":
        unsigned = samples.dtype.kind == "u"
        scale = float(1 << (8 * samples.dtype.itemsize - 1))
        samples = samples.astype(np.float32) / scale
        if unsigned:
            samples -= 1
    elif samples.dtype.kind != "f":
        raise ValueError("Expected integer PCM or floating-point WAV audio.")
    if samples.ndim == 2:
        samples = samples.mean(axis=1)
    if not samples.size or not np.isfinite(samples).all():
        raise ValueError("Expected non-empty, finite WAV audio.")
    if rate != RATE:
        divisor = gcd(rate, RATE)
        samples = signal.resample_poly(samples, RATE // divisor, rate // divisor)
    return np.ascontiguousarray(samples.clip(-1, 1), dtype=np.float32)


def write_wav(path, samples):
    with path.open("xb") as stream:
        pcm = np.rint(samples * 32768).clip(-32768, 32767).astype(np.int16)
        wavfile.write(stream, RATE, pcm)


def align_reference(reference, microphone):
    """Estimate a constant offset within ±1 s, keeping the microphone timeline."""
    # Use the first five seconds, which should include a speaker-only lead-in.
    far = reference[: 5 * RATE]
    near = microphone[: 5 * RATE]
    scores = signal.correlate(near, far, method="fft")
    lags = signal.correlation_lags(len(near), len(far))
    allowed = np.abs(lags) <= RATE
    peak = np.argmax(np.abs(scores[allowed]))
    delay = int(lags[allowed][peak])
    if abs(scores[allowed][peak]) <= 1e-9:
        raise ValueError("No signal available for alignment.")
    aligned = np.zeros_like(microphone)
    destination = max(0, delay)
    source = max(0, -delay)
    count = min(len(reference) - source, len(aligned) - destination)
    aligned[destination : destination + count] = reference[source : source + count]
    return aligned, delay


def cancel(reference, microphone, canceller):
    padding = (-len(microphone)) % FRAME
    near = np.pad(microphone, (0, padding))
    far = np.pad(reference, (0, padding))
    result = np.empty_like(near)
    timings = []
    for start in range(0, len(near), FRAME):
        frame = slice(start, start + FRAME)
        near_frame, far_frame = near[frame], far[frame]
        before = perf_counter_ns()
        filtered = canceller.process(near_frame, far_frame)
        timings.append((perf_counter_ns() - before) / 1e6)
        result[frame] = filtered
    return result[: len(microphone)], timings


def power(samples):
    return np.mean(np.square(samples, dtype=np.float64))


def ratio_db(numerator, denominator):
    return 10 * np.log10(max(numerator, 1e-12) / max(denominator, 1e-12))


def voice_metrics(samples, clean_voice):
    voice_power = power(clean_voice)
    if voice_power <= 1e-12:
        raise ValueError("Clean speech must be audible in the overlap interval.")
    gain = np.mean(samples.astype(np.float64) * clean_voice) / voice_power
    return ratio_db(gain**2, 1), ratio_db(voice_power, power(samples - clean_voice))


def record(clip, output, repository, devices):
    output = output.resolve()
    if output.is_relative_to(repository.resolve()) or any(
        (parent / ".git").exists() for parent in (output, *output.parents)
    ):
        raise ValueError("Choose a new recording folder outside the repository.")
    reference = read_wav(clip)
    if len(reference) > 30 * RATE:
        raise ValueError("Recording mode accepts a test clip of at most 30 seconds.")
    reference = np.pad(reference, (RATE // 2, RATE))
    output.mkdir(parents=True, exist_ok=False)
    print(
        f"🎙️  Playing the test clip and recording the default microphone for "
        f"{len(reference) / RATE:.1f} s.\n    Saving locally in {output}",
        flush=True,
    )
    if devices is None:
        import sounddevice as devices
    microphone = devices.playrec(
        reference[:, None], samplerate=RATE, channels=1, dtype="float32", blocking=True
    )
    if devices.get_status():
        raise ValueError("Audio I/O reported an overflow or underflow. Repeat the take.")
    write_wav(output / "reference.wav", reference)
    write_wav(output / "microphone.wav", microphone[:, 0])
    print("💾  Saved reference.wav and microphone.wav.")


def interval(bounds, length):
    start, end = (round(seconds * RATE) for seconds in bounds)
    if not 0 <= start < end <= length:
        raise ValueError("Measurement intervals must be within the microphone WAV.")
    return slice(start, end)


def words(text):
    return re.findall(r"\w+(?:['’]\w+)*", text.casefold().replace("’", "'"))


def word_errors(expected, actual):
    previous = list(range(len(actual) + 1))
    for row, wanted in enumerate(expected, 1):
        current = [row]
        for column, heard in enumerate(actual, 1):
            current.append(min(previous[column] + 1, current[-1] + 1,
                               previous[column - 1] + (wanted != heard)))
        previous = current
    return previous[-1]


def score_speech(model_path, transcript_path, raw, filtered, language):
    from faster_whisper import WhisperModel

    if not model_path.is_dir():
        raise ValueError("Provide an existing local faster-whisper model directory.")
    expected = words(transcript_path.read_text(encoding="utf-8-sig"))
    if not expected:
        raise ValueError("Provide the words spoken during overlap.")
    model = WhisperModel(str(model_path), device="cpu", compute_type="int8",
                         local_files_only=True)
    scores = []
    for audio in (raw, filtered):
        segments, _ = model.transcribe(audio, language=language)
        heard = words(" ".join(segment.text for segment in segments))
        scores.append(word_errors(expected, heard))
    print(f"🗣️  Overlap word errors before/after: {scores[0]}/{scores[1]} "
          f"over {len(expected)} reference words "
          f"({scores[0] / len(expected):.1%}/{scores[1] / len(expected):.1%} WER)")


class EmojiParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, f"❌  {message}\n    Use --help for usage.\n")


def main():
    parser = EmojiParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("microphone", type=Path, nargs="?")
    parser.add_argument("--record", type=Path, metavar="NEW_FOLDER")
    parser.add_argument("--echo-only", type=float, nargs=2, metavar=("START", "END"))
    parser.add_argument("--overlap", type=float, nargs=2, metavar=("START", "END"))
    parser.add_argument("--clean-voice", type=Path, help="Time-aligned clean speech WAV")
    parser.add_argument("--asr-model", type=Path, help="Local faster-whisper model directory")
    parser.add_argument("--transcript", type=Path, help="Expected overlap words in a UTF-8 file")
    parser.add_argument("--language", help="Whisper language code for both decodes")
    parser.add_argument("--filtered", type=Path, help="Save filtered WAV to a new file")
    args = parser.parse_args()
    if args.record is not None:
        if any(value is not None for value in (
            args.microphone, args.echo_only, args.overlap, args.clean_voice,
            args.asr_model, args.transcript, args.language, args.filtered,
        )):
            parser.error("--record takes a reference clip and a new folder only.")
        record(args.reference, args.record, REPO, None)
        return
    if args.microphone is None or args.echo_only is None:
        parser.error("Supply both WAV files and a speaker-only interval with --echo-only.")
    if bool(args.asr_model) != bool(args.transcript):
        parser.error("--asr-model and --transcript must be supplied together.")
    if (args.clean_voice or args.asr_model) and args.overlap is None:
        parser.error("Speech scoring requires --overlap START END.")
    if args.language and not args.asr_model:
        parser.error("--language requires --asr-model.")

    from pywebrtc_audio import EchoCanceller

    raw = read_wav(args.microphone)
    reference, delay = align_reference(read_wav(args.reference), raw)
    echo_only = interval(args.echo_only, len(raw))
    if power(reference[echo_only]) <= 1e-12 or power(raw[echo_only]) <= 1e-12:
        raise ValueError("Select an echo-only interval with active playback and microphone signal.")
    overlap = interval(args.overlap, len(raw)) if args.overlap else None
    if overlap is not None and echo_only.start < overlap.stop and overlap.start < echo_only.stop:
        raise ValueError("Echo-only and overlap intervals must be disjoint.")
    filtered, timings = cancel(reference, raw, EchoCanceller(sample_rate=RATE))
    print(f"🔊  Reference offset: {delay * 1000 / RATE:+.2f} ms")
    reduction = ratio_db(power(raw[echo_only]), power(filtered[echo_only]))
    print(f"📉  Echo-only reduction (including noise): {reduction:.2f} dB")
    print(f"⏱️  AEC time per 10 ms frame: mean {np.mean(timings):.3f} ms, "
          f"p95 {np.percentile(timings, 95):.3f} ms ({len(timings)} frames)")
    if args.clean_voice:
        clean = read_wav(args.clean_voice)
        if len(clean) < overlap.stop:
            raise ValueError("Clean speech WAV must cover the microphone overlap interval.")
        for label, audio in (("Before", raw), ("After", filtered)):
            gain, quality = voice_metrics(audio[overlap], clean[overlap])
            print(f"    {label}: speech gain {gain:+.2f} dB, "
                  f"speech-to-error ratio {quality:+.2f} dB")
    if args.asr_model:
        score_speech(args.asr_model, args.transcript, raw[overlap],
                     filtered[overlap], args.language)
    if not (args.asr_model or args.clean_voice):
        print("🗣️  Speech effect unmeasured. Supply clean speech or an offline model and transcript.")
    if args.filtered:
        write_wav(args.filtered, filtered)
        print(f"💾  Saved filtered WAV in {args.filtered}.")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        print(f"❌  {error}", file=sys.stderr)
        sys.exit(1)
