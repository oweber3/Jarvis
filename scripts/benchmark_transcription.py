"""Compare local faster-whisper models on WAV files and JSON references."""

import argparse
import json
from pathlib import Path
import time
import wave

from benchmark_voice_turn import timing_summary


def load_samples(folder, references):
    with references.open(encoding="utf-8-sig") as source:
        expected = json.load(source)
    if not isinstance(expected, dict) or not expected or not all(
        isinstance(text, str) for text in expected.values()
    ):
        raise ValueError("Reference JSON must map WAV filenames to transcript strings.")
    files = {path.name: path.resolve() for path in folder.iterdir() if path.suffix.lower() == ".wav"}
    if files.keys() != expected.keys():
        raise ValueError("Reference JSON must cover every WAV file in the recordings folder.")
    samples = []
    for name, audio in sorted(files.items()):
        if not audio.is_relative_to(folder) or not audio.is_file():
            raise ValueError("Each WAV must be a file inside the recordings folder.")
        with wave.open(str(audio), "rb") as header:
            if header.getnframes() == 0:
                raise ValueError("Each WAV must contain audio.")
        samples.append((audio, expected[name].strip()))
    if not any(text.split() for _, text in samples):
        raise ValueError("The corpus must contain at least one reference word.")
    return samples


def load_model(model_dir, device, compute_type):
    # A complete local export prevents faster-whisper from fetching a model
    # or falling back to a hosted tokenizer.
    if not all((model_dir / name).is_file() for name in ("model.bin", "tokenizer.json")):
        raise ValueError("A local faster-whisper export must contain model.bin and tokenizer.json.")
    from faster_whisper import WhisperModel

    model = WhisperModel(str(model_dir), device=device, compute_type=compute_type, local_files_only=True)

    def transcribe(audio):
        segments, _ = model.transcribe(str(audio))
        return " ".join(segment.text.strip() for segment in segments if segment.text.strip())

    return transcribe


def word_errors(reference, hypothesis):
    previous = list(range(len(hypothesis) + 1))
    for index, reference_word in enumerate(reference, 1):
        current = [index]
        for column, hypothesis_word in enumerate(hypothesis, 1):
            current.append(min(previous[column] + 1, current[-1] + 1,
                               previous[column - 1] + (reference_word != hypothesis_word)))
        previous = current
    return previous[-1]


def report_model(index, transcribe, samples, show_transcripts):
    times = []
    exact = errors = reference_words = 0
    for number, (audio, reference) in enumerate(samples, 1):
        started = time.perf_counter()
        hypothesis = transcribe(audio).strip()
        times.append((time.perf_counter() - started) * 1000)
        exact += reference == hypothesis
        words = reference.split()
        reference_words += len(words)
        errors += word_errors(words, hypothesis.split())
        if show_transcripts:
            print(f"    📝 Model {index}, clip {number}: reference {reference!r}, hypothesis {hypothesis!r}")
    wer = 100 * errors / reference_words
    print(f"  🔹 Model {index}: exact {exact}/{len(samples)}, WER {wer:.2f}%, {timing_summary(times)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recordings", type=Path, help="folder of PCM WAV recordings outside Git checkouts")
    parser.add_argument("references", type=Path, help="JSON object mapping WAV filenames to transcripts")
    parser.add_argument("--model", action="append", required=True, type=Path,
                        help="local faster-whisper export directory, repeat for each model")
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--compute-type", default="int8")
    parser.add_argument("--show-transcripts", action="store_true")
    args = parser.parse_args(argv)
    try:
        folder = args.recordings.resolve(strict=True)
        checkout = Path(__file__).resolve().parents[1]
        if folder.is_relative_to(checkout) or any(
            (parent / ".git").exists() for parent in (folder, *folder.parents)
        ):
            parser.error("⚠️ The recordings folder must be outside the repository and other Git checkouts.")
        samples = load_samples(folder, args.references)
    except (OSError, ValueError, wave.Error, EOFError):
        parser.error("⚠️ Supply a readable folder of PCM WAV files and a matching JSON reference list.")

    print(f"🎙️ Transcription benchmark ({len(samples)} clips, models in argument order)")
    for index, directory in enumerate(args.model, 1):
        try:
            transcribe = load_model(directory.resolve(), args.device, args.compute_type)
            report_model(index, transcribe, samples, args.show_transcripts)
        except (ImportError, OSError, ValueError, RuntimeError):
            parser.exit(1, f"  ⚠️ Model {index} could not run. Check its local export, dependencies and device.\n")
        del transcribe
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
