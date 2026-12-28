"""Compare local faster-whisper models on WAV files and JSON references."""

import argparse
import json
from pathlib import Path
import re
import sys
import time
import unicodedata
from unittest.mock import patch
import wave

from benchmark_voice_turn import configure_cli_output, timing_summary


def load_samples(folder, references):
    with references.open(encoding="utf-8-sig") as source:
        expected = json.load(source)
    if not isinstance(expected, dict) or not expected:
        raise ValueError("Reference JSON must map WAV filenames to transcripts.")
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
        alternatives = expected[name]
        if isinstance(alternatives, str):
            alternatives = [alternatives]
        if not isinstance(alternatives, list) or not alternatives or not all(
            isinstance(text, str) for text in alternatives
        ):
            raise ValueError("Each WAV needs a transcript string or a nonempty list of strings.")
        samples.append((audio, alternatives))
    if not any(normalise_words(text) for _, alternatives in samples for text in alternatives):
        raise ValueError("The corpus must contain at least one reference word.")
    return samples


def prepare_device(device):
    if sys.platform == "win32" and device == "cuda":
        # The listener's probe logs paths and normally checks debug settings.
        # Suppress that routing for this standalone benchmark.
        with patch("jarvis.debug.debug_log", lambda *_: None):
            from jarvis.listening import listener

            with patch.object(listener, "debug_log", lambda *_: None):
                resolved_device, _ = listener._probe_windows_cuda_libraries(device)
        if resolved_device != device:
            raise RuntimeError("CUDA libraries are unavailable.")


def load_model(model_dir, device, compute_type, options):
    # A complete local export prevents faster-whisper from fetching a model
    # or falling back to a hosted tokenizer.
    if not all((model_dir / name).is_file() for name in ("model.bin", "tokenizer.json")):
        raise ValueError("A local faster-whisper export must contain model.bin and tokenizer.json.")
    from faster_whisper import WhisperModel

    model = WhisperModel(str(model_dir), device=device, compute_type=compute_type, local_files_only=True)

    def transcribe(audio):
        segments, _ = model.transcribe(str(audio), **options)
        return " ".join(segment.text.strip() for segment in segments if segment.text.strip())

    return transcribe


def normalise_words(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("’", "'").replace("ʼ", "'")
    characters = [" " if char != "'" and unicodedata.category(char).startswith("P") else char
                  for char in text]
    return [word for token in "".join(characters).split() if (word := token.strip("'"))]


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
    transcribe(samples[0][0])
    times = []
    exact = errors = reference_words = 0
    for number, (audio, alternatives) in enumerate(samples, 1):
        started = time.perf_counter()
        hypothesis = transcribe(audio).strip()
        times.append((time.perf_counter() - started) * 1000)
        words = normalise_words(hypothesis)
        references = [(reference, normalise_words(reference)) for reference in alternatives]
        distance, selected = min((word_errors(reference, words), position)
                                 for position, (_, reference) in enumerate(references))
        exact += distance == 0
        reference_words += len(references[selected][1])
        errors += distance
        if show_transcripts:
            print(f"    📝 Model {index}, clip {number}: reference {alternatives[selected]!r}, hypothesis {hypothesis!r}")
    wer = f"{100 * errors / reference_words:.2f}%" if reference_words else "unavailable"
    print(f"  🔹 Model {index}: exact {exact}/{len(samples)}, WER {wer}, {timing_summary(times)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recordings", type=Path, help="folder of PCM WAV recordings outside Git checkouts")
    parser.add_argument("references", type=Path, help="JSON object mapping WAV filenames to transcripts")
    parser.add_argument("--model", action="append", required=True, type=Path,
                        help="local faster-whisper export directory, repeat for each model")
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--compute-type", default="int8")
    parser.add_argument("--language", help="Whisper language code, with automatic detection by default")
    parser.add_argument("--beam-size", type=int, default=5)
    parser.add_argument("--hint-words-file", type=Path, help="UTF-8 file with one hint per line")
    timestamps = parser.add_mutually_exclusive_group()
    timestamps.add_argument("--without-timestamps", action="store_true", default=None)
    timestamps.add_argument("--with-timestamps", action="store_false", dest="without_timestamps")
    parser.add_argument("--previous-context", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--show-transcripts", action="store_true")
    args = parser.parse_args(argv)
    if args.language and not re.fullmatch(r"[a-z]{2,3}", args.language):
        parser.error("⚠️ Use a two- or three-letter lowercase Whisper language code.")
    if args.beam_size < 1:
        parser.error("⚠️ --beam-size must be positive.")
    try:
        folder = args.recordings.resolve(strict=True)
        checkout = Path(__file__).resolve().parents[1]
        if folder.is_relative_to(checkout) or any(
            (parent / ".git").exists() for parent in (folder, *folder.parents)
        ):
            parser.error("⚠️ The recordings folder must be outside the repository and other Git checkouts.")
        samples = load_samples(folder, args.references)
        hints = args.hint_words_file.read_text(encoding="utf-8-sig").splitlines() if args.hint_words_file else []
        hints = [line.strip() for line in hints if line.strip()]
    except (OSError, ValueError, wave.Error, EOFError, RuntimeError) as error:
        parser.error(f"⚠️ Could not read the WAV corpus, reference list or hints ({type(error).__name__}).")

    cpu = args.device == "cpu"
    options = {
        "language": args.language,
        "beam_size": args.beam_size,
        "without_timestamps": cpu if args.without_timestamps is None else args.without_timestamps,
        "condition_on_previous_text": not cpu if args.previous_context is None else args.previous_context,
        "vad_filter": False,
    }
    if hints:
        options["hotwords"] = " ".join(hints)
    try:
        prepare_device(args.device)
    except (ImportError, OSError, RuntimeError) as error:
        parser.exit(1, f"⚠️ Could not prepare the requested device ({type(error).__name__}).\n")

    print(f"🎙️ Transcription benchmark ({len(samples)} clips, models in argument order)")
    print(f"  ⚙️ Device {args.device}, compute type {args.compute_type}, language {args.language or 'auto'}, "
          f"beam size {args.beam_size}, hint words {len(hints)}, VAD off")
    print(f"  ⚙️ Timestamps {'off' if options['without_timestamps'] else 'on'}, "
          f"previous context {'on' if options['condition_on_previous_text'] else 'off'}")
    print("  🔥 One untimed warm-up on the first clip per model")
    for index, directory in enumerate(args.model, 1):
        try:
            transcribe = load_model(directory.resolve(), args.device, args.compute_type, options)
            report_model(index, transcribe, samples, args.show_transcripts)
        except (ImportError, OSError, ValueError, RuntimeError, TypeError) as error:
            parser.exit(1, f"  ⚠️ Model {index} could not run ({type(error).__name__}).\n")
        del transcribe
    return 0


if __name__ == "__main__":
    configure_cli_output()
    raise SystemExit(main())
