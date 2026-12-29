# Voice benchmarks

Run these commands from the checkout root in PowerShell with the project environment available.

```powershell
$env:PYTHONPATH = "$PWD/src"
& .mamba_env/python.exe scripts/benchmark_voice_turn.py --turns 30
& .mamba_env/python.exe scripts/benchmark_voice_turn.py --turns 30 --skip-judge
```

The synthetic run feeds PCM through fake transcription, judgement, reply and synthesis stages. It uses Jarvis's voice queue and first-audio callback with an in-memory sink. Models, audio devices, the live assistant, user settings and databases are unnecessary. Timing starts at the end of the synthetic input and includes writing timing marks to a temporary file. Use this run to check instrumentation and stage coverage. The figures measure the harness and queue on this machine.

Each stage shows the median and nearest-rank 90th percentile in milliseconds since speech end, with its sample count. A stage with zero samples is shown as `absent`.
Both benchmark commands write UTF-8 to the console, pipes and redirected files.

## Overlap with intent judgement

```powershell
& .mamba_env/python.exe scripts/benchmark_voice_turn.py --turns 10 --judge-delay-ms 500
```

The paired run passes synthetic transcripts through the listener and reply engine. It alternates the baseline (early sending disabled) and the selected configuration, excluding a warm-up pair per route. Local mode and cloud mode with the setting off use ordinary dispatch in both halves. They show timing noise. Only cloud mode with the setting on can start early. The early call count records how often the first reply model call started before the judge finished.

The transcript arrives after the collection pause. The judge and the first local routing call or fake cloud request each take the supplied delay. The listener ticks every millisecond. Delivery marks the hand-off to speech. There is no live provider, model, microphone or playback. Each gain is the median of paired differences.

With 500 ms per simulated call, ten pairs per route on Windows gave these times in milliseconds from transcript arrival.

| Route | Early calls | Baseline first call | Selected first call | Start gain | Delivery gain | Judge, baseline | Judge, selected |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Local | 0/10 | 501.9 | 502.1 | -0.1 | -0.1 | 500.8 | 500.5 |
| Cloud, early sending off | 0/10 | 501.6 | 502.1 | -0.5 | -0.7 | 500.7 | 500.8 |
| Cloud, early sending on | 10/10 | 502.2 | 0.8 | 501.4 | 500.3 | 500.7 | 500.9 |

A separate simulation queues a reply first on a single worker. It added 500.2 ms to judgement. Local mode and an API sharing the judge's host and port always wait for dispatch. The opt-in result assumes identical wording, independent servers and no further speech. Live latency also depends on model loading, transport, listener ticks and remaining collection time.

## Local timing traces

Start Jarvis from a shell with `JARVIS_VOICE_LATENCY_FILE` set to a writable file on a local disk to append timing records. Choose a fresh file for each capture. Leave the variable unset for ordinary use. The trace contains fixed stage labels, relative times, optional durations and random turn IDs. Each speech-end anchor groups the marks for one utterance. A request that spans several utterances can therefore produce several groups.

```powershell
$env:JARVIS_VOICE_LATENCY_FILE = Join-Path $env:TEMP 'jarvis-voice-timings.jsonl'
# After capturing voice turns and stopping Jarvis, read the trace locally.
& .mamba_env/python.exe scripts/benchmark_voice_turn.py --trace $env:JARVIS_VOICE_LATENCY_FILE
Remove-Item Env:JARVIS_VOICE_LATENCY_FILE
```

The listener measures the transcript stage when Whisper and speaker verification have finished. The reply start is estimated from the completion mark and engine duration. A live path without a first-text hook shows that stage as `absent`. First audio is measured at the output callback, before any hardware playback delay.

## Transcription comparison

Keep the corpus outside Git checkouts. Put PCM WAV files in a single folder and provide a UTF-8 JSON object mapping every WAV filename to a reference transcript or a list of acceptable transcripts. For example, `{"clip-01.wav": ["Set a timer for 5 minutes.", "Set a timer for five minutes."]}`. Supply paths to complete local faster-whisper exports, including their `model.bin` and `tokenizer.json` files. `--model` can be repeated. Results identify models by their argument order.

```powershell
& .mamba_env/python.exe scripts/benchmark_transcription.py `
    C:/Bench/recordings C:/Bench/references.json `
    --model C:/Models/whisper-tiny --model C:/Models/whisper-base
```

CPU with `int8` is the default. Use `--device cuda` for a GPU comparison. On Windows, the benchmark uses the listener's CUDA library probe and requires CUDA to be available for a CUDA run. Set `--compute-type`, `--language` or `--beam-size` to reproduce a specific setup. The defaults follow the listener's faster-whisper call, with automatic language detection, beam size 5, VAD filtering off and no hints. CPU omits timestamps and drops earlier context. CUDA enables both. Override those settings with `--with-timestamps` or `--without-timestamps` and `--previous-context` or `--no-previous-context`. Supply `--hint-words-file` to pass a UTF-8 list of hints, one per line, as faster-whisper hotwords. The report gives only the hint count.

Each model warms up on the first clip once before timing. Per-file latency includes audio decoding and consuming every segment, and excludes model loading and warm-up. The benchmark scores the first clip along with the rest of the corpus.

Scoring compares Unicode-normalised, case-folded words, treating punctuation as word boundaries and preserving internal apostrophes. Write numbers in each reference as you expect them to be recognised, or list accepted forms as alternatives. For each clip the scorer uses the alternative with the fewest word edits, breaking ties by reference order. Exact matches require zero edits. Word error rate divides total edits by total words in the selected references. The script prints totals by default. Use `--show-transcripts` to print selected references and hypotheses locally.

## Measured runs

The following times are in milliseconds. The synthetic run used 30 turns for each setting.

| Stage | Median / p90 with judge | Median / p90 with judge bypassed |
| --- | ---: | ---: |
| Speech end | 0.000 / 0.000 | 0.000 / 0.000 |
| Transcript | 0.000 / 1.003 | 0.503 / 1.063 |
| Judge | 0.503 / 1.181 | absent |
| Reply start | 1.001 / 1.392 | 0.506 / 1.507 |
| First text | 1.006 / 1.544 | 1.004 / 1.517 |
| First audio | 1.508 / 2.045 | 1.502 / 2.018 |

The transcription runs used two short clips generated by Windows speech synthesis directly to WAV and cached models with `int8`. These clips check the benchmark and offline model loading.

| Model | Device | Exact | Word error rate | Median (ms) | p90 (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| Systran faster-whisper-tiny | CPU | 1/2 | 6.25% | 262.911 | 265.000 |
| Systran faster-whisper-base | CPU | 1/2 | 6.25% | 464.250 | 466.023 |
| Systran faster-whisper-tiny | CUDA | 1/2 | 6.25% | 136.113 | 148.406 |
